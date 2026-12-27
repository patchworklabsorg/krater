"""Whether jobs on a partner's machine may have a shell (docs/compute/shell.md): the partner agreed, and the machine
passed the escape test with one."""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import ComputeInstance, PartnerAssignment
from krater.partner.sites import SitesError, current


def _assignment(session: Session, instance: ComputeInstance) -> PartnerAssignment | None:
    try:
        return session.get(PartnerAssignment, uuid.UUID(instance.provider_instance_id or ""))
    except ValueError:
        return None


def proven(session: Session, instance: ComputeInstance) -> bool | None:
    """Whether the machine passed the test. None: its agent is too old to know of it."""
    assignment = _assignment(session, instance)
    return assignment.machine.shell_proven if assignment is not None else None


def agreed(session: Session, instance: ComputeInstance) -> bool:
    """Read afresh, so that taking `shells` out of the sites file also ends the sessions there."""
    try:
        sites = current(get_settings().partner_sites_file)
    except SitesError:
        return False
    assignment = _assignment(session, instance)
    site = sites.get(assignment.machine.site_code) if assignment is not None else None
    return site is not None and site.shells and not site.ended


__all__ = ["agreed", "proven"]
