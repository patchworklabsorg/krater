"""Budget ledger arithmetic.

A project's budget ceiling is never stored directly: it's the sum of its append-only `BudgetEntry`
rows. Spend is the latest `SpendSnapshot` estimate (or 0 if none has been taken yet). Nothing here
ever updates or deletes a ledger row.
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import BudgetEntry, BudgetEntryKind, Project, ProjectRevision, SpendSnapshot
from krater.services.actor import Actor


def ceiling_cents(session: Session, project: Project) -> int:
    """The project's current budget ceiling: the sum of all its `BudgetEntry.amount_cents`."""
    total = session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(BudgetEntry.amount_cents), 0)).where(
            BudgetEntry.project_id == project.id
        )
    )
    return int(total or 0)


def format_cents(cents: int) -> str:
    """Format integer cents as a dollar string, e.g. `-4050 -> "-$40.50"`, `100000 -> "$1,000.00"`."""
    sign = "-" if cents < 0 else ""
    whole, remainder = divmod(abs(cents), 100)
    return f"{sign}${whole:,}.{remainder:02d}"


def latest_snapshot(session: Session, project: Project) -> SpendSnapshot | None:
    """The project's latest spend snapshot, or `None` before any spend."""
    return session.scalars(
        sa.select(SpendSnapshot)
        .where(SpendSnapshot.project_id == project.id)
        .order_by(SpendSnapshot.taken_at.desc())
        .limit(1)
    ).first()


def latest_spend_cents(session: Session, project: Project) -> int:
    """The project's most recent estimated spend, or 0 if no `SpendSnapshot` has been taken yet."""
    latest = latest_snapshot(session, project)
    return latest.estimated_spend_cents if latest else 0


def ceilings_and_spends(session: Session, project_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[int, int]]:
    """`ceiling_cents` and `latest_spend_cents` of many projects, in one query."""
    ceiling = (
        sa.select(sa.func.coalesce(sa.func.sum(BudgetEntry.amount_cents), 0))
        .where(BudgetEntry.project_id == Project.id)
        .scalar_subquery()
    )
    spend = (
        sa.select(SpendSnapshot.estimated_spend_cents)
        .where(SpendSnapshot.project_id == Project.id)
        .order_by(SpendSnapshot.taken_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    rows = session.execute(sa.select(Project.id, ceiling, spend).where(Project.id.in_(project_ids)))
    return {project_id: (int(total), int(spent or 0)) for project_id, total, spent in rows}


def remaining_cents(session: Session, project: Project) -> int:
    """Ceiling minus latest spend. Can be negative if spend has overrun the ceiling."""
    return ceiling_cents(session, project) - latest_spend_cents(session, project)


def add_entry(
    session: Session,
    *,
    project: Project,
    kind: BudgetEntryKind,
    amount_cents: int,
    actor: Actor,
    reason: str | None = None,
    revision: ProjectRevision | None = None,
) -> BudgetEntry:
    """Append a `BudgetEntry` to the project's ledger and return it. Internal: flushes, doesn't commit.

    `amount_cents` is signed (negative for reclaims and budget-decreasing amendments/adjustments).
    Used by `projects.py`'s approval/admin/reclaim effects; not meant to be called directly by routers.
    """
    entry = BudgetEntry(
        project_id=project.id,
        kind=kind,
        amount_cents=amount_cents,
        actor_id=actor.user.id,
        reason=reason,
        revision_id=revision.id if revision is not None else None,
    )
    session.add(entry)
    session.flush()
    return entry
