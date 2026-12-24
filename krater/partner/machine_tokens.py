"""One token for each partner machine (docs/compute/partner.md "Tokens").

A machine's agent signs in with a token that works for that machine only. The agent makes it and sends its sha256
(`ask`), signed in with the site's token. Krater never sends a token, so an answer that gets lost costs nothing: the
agent asks again for the same one.

- A machine from before (`PartnerMachine.site_token_ok`) gets its token at once, the first time its agent asks. Until
  then it may use the site's token, so an agent that wasn't updated yet goes on.
- Every other machine waits for an admin (`approve`), who compares the token's `fingerprint` with the one in the
  machine's journal. Until then it gets no jobs.
- With its own token, a machine can't be spoken for with the site's. All that the site's token still does is ask.
- An admin can `cancel` a machine's token: its jobs move, and its agent makes another one, which waits for an admin.

A token is in no log line, audit event or error. The audit events name the machine by its code and key only.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import PartnerAssignment, PartnerMachine, PartnerName
from krater.partner.sites import Site, Sites
from krater.services import audit
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed

logger = logging.getLogger(__name__)

AUDIT_ASSIGNED = "partner_machine_token_assigned"
AUDIT_APPROVED = "partner_machine_token_approved"
AUDIT_CANCELLED = "partner_machine_token_cancelled"
AUDIT_REMOVED = "partner_machine_removed"

SHA256_RE = re.compile(r"[0-9a-f]{64}")

#: What `ask` answers. The agent knows these words (`runner/agenttoken.go`).
ASSIGNED = "assigned"  # the token works from now on
WAITING = "waiting"  # an admin must approve it
CANCELLED = "cancelled"  # an admin cancelled this very token: make another one
TAKEN = "taken"  # the machine has another token, which an admin must cancel first


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def fingerprint(token_sha256: str) -> str:
    """The start of a token's sha256, as the agent writes it to the machine's journal: `3f9a 0c1d 77e2 b804`."""
    return " ".join(token_sha256[at : at + 4] for at in range(0, 16, 4))


def machine_for(session: Session, sites: Sites, token: str) -> tuple[Site, PartnerMachine] | None:
    """The machine whose own token is `token`, with its live site. The caller locks the row and checks it again."""
    if not token or len(token) > 200:
        return None
    machine = session.scalar(sa.select(PartnerMachine).where(PartnerMachine.token_sha256 == digest(token)))
    site = sites.get(machine.site_code) if machine is not None else None
    if machine is None or site is None or site.ended:
        return None
    return site, machine


def ask(session: Session, machine: PartnerMachine, token_sha256: object, *, now: datetime) -> str:
    """The agent of `machine`, whose row the caller locked, asks for the token with this sha256."""
    if not isinstance(token_sha256, str) or not SHA256_RE.fullmatch(token_sha256):
        raise ValidationFailed({"token_sha256": "Give the token's sha256 as 64 lowercase hex digits."})
    if token_sha256 == machine.token_sha256:
        return ASSIGNED  # the answer to an earlier ask got lost
    if token_sha256 == machine.cancelled_sha256:
        return CANCELLED
    if machine.token_sha256 is not None:
        refuse_site_token(machine, now=now)
        return TAKEN
    if session.scalar(sa.select(PartnerMachine.id).where(PartnerMachine.token_sha256 == token_sha256)) is not None:
        raise ValidationFailed({"token_sha256": "Another machine has this token. Make one for each machine."})
    if machine.site_token_ok:
        _assign(machine, token_sha256, now=now)
        audit.record(session, None, AUDIT_ASSIGNED, payload={"machine": machine.name})
        logger.info("krater.partner: %s has a token of its own now", machine.name)
        return ASSIGNED
    if machine.asked_sha256 != token_sha256:
        machine.asked_sha256, machine.asked_at = token_sha256, now
        logger.info("krater.partner: %s waits for an admin to approve its token", machine.name)
    return WAITING


def refuse_site_token(machine: PartnerMachine, *, now: datetime) -> None:
    """Somebody used the site's token for a machine that has its own: admins see when."""
    machine.refused_at = now
    logger.warning("krater.partner: the site's token was used for %s, which has its own", machine.name)


def _assign(machine: PartnerMachine, token_sha256: str, *, now: datetime) -> None:
    machine.token_sha256, machine.token_at = token_sha256, now
    machine.asked_sha256 = machine.asked_at = machine.refused_at = None
    machine.site_token_ok = False


# -- Admins --------------------------------------------------------------------------------------------------------


def _locked(session: Session, actor: Actor, machine_id: uuid.UUID, reason: str) -> tuple[PartnerMachine, str]:
    if not actor.is_admin:
        raise NotAllowed("Only an admin decides about partner machines.")
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    machine = session.scalar(
        sa.select(PartnerMachine)
        .where(PartnerMachine.id == machine_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if machine is None:
        raise NotFound("No such machine.")
    return machine, reason.strip()


def approve(
    session: Session, actor: Actor, machine_id: uuid.UUID, *, asked_sha256: str, reason: str, now: datetime
) -> PartnerMachine:
    """Give the machine the token that it asks for: `asked_sha256`, the one whose fingerprint the admin saw."""
    machine, reason = _locked(session, actor, machine_id, reason)
    if machine.asked_sha256 is None:
        raise InvalidState(f"{machine.name} doesn't ask for a token.")
    if machine.asked_sha256 != asked_sha256:
        raise InvalidState(f"{machine.name} asks for another token now. Compare the new fingerprint.")
    if session.scalar(sa.select(PartnerMachine.id).where(PartnerMachine.token_sha256 == asked_sha256)) is not None:
        raise InvalidState(f"Another machine already has the token that {machine.name} asks for.")
    _assign(machine, asked_sha256, now=now)
    audit.record(session, actor, AUDIT_APPROVED, payload={"machine": machine.name}, reason=reason)
    session.flush()
    return machine


def cancel(session: Session, actor: Actor, machine_id: uuid.UUID, *, reason: str) -> PartnerMachine:
    """End the machine's token, or its use of the site's. Krater gives it no jobs until an admin approves another one,
    and its jobs move on the scheduler's next pass."""
    machine, reason = _locked(session, actor, machine_id, reason)
    if not machine.trusted:
        raise InvalidState(f"{machine.name} has no token to cancel.")
    if machine.token_sha256 is not None:
        machine.cancelled_sha256 = machine.token_sha256
    machine.token_sha256 = machine.token_at = machine.asked_sha256 = machine.asked_at = machine.refused_at = None
    machine.site_token_ok = False
    audit.record(session, actor, AUDIT_CANCELLED, payload={"machine": machine.name}, reason=reason)
    session.flush()
    return machine


def remove(session: Session, actor: Actor, machine_id: uuid.UUID, *, reason: str) -> str:
    """Take a machine that never had a job off the list, and after a partner's last one the partner's name too: no page
    shows it any more. One whose agent still runs comes back, and waits again."""
    machine, reason = _locked(session, actor, machine_id, reason)
    if machine.trusted:
        raise InvalidState(f"{machine.name} has a token. Cancel it first.")
    if session.scalar(sa.select(PartnerAssignment.id).where(PartnerAssignment.machine_id == machine.id).limit(1)):
        raise InvalidState(f"{machine.name} has had jobs, so it stays on the list.")
    name, code = machine.name, machine.site_code
    session.delete(machine)
    session.flush()
    others = sa.exists().where(PartnerMachine.site_code == code)
    session.execute(sa.delete(PartnerName).where(PartnerName.site_code == code, ~others))
    audit.record(session, actor, AUDIT_REMOVED, payload={"machine": name}, reason=reason)
    session.flush()
    return name


__all__ = [
    "ASSIGNED",
    "CANCELLED",
    "TAKEN",
    "WAITING",
    "approve",
    "ask",
    "cancel",
    "digest",
    "fingerprint",
    "machine_for",
    "refuse_site_token",
    "remove",
]
