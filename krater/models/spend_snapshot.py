"""SpendSnapshot: an estimated-spend reading written by Krater Compute's spend loop."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.enums import SpendSource, pg_enum
from krater.models.mixins import UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.project import Project


class SpendSnapshot(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "spend_snapshots"
    __table_args__ = (sa.Index("ix_spend_snapshots_project_id_taken_at", "project_id", "taken_at"),)

    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False)
    estimated_spend_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # The same spend at the providers' own prices, before any price multiplier, and without the providers that bill
    # nothing (`krater.compute.spend`): what the organization's spending caps count. Null where it is the same as
    # `estimated_spend_cents` (every snapshot from before multipliers, and every one not written by the scheduler).
    list_spend_cents: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # The part paid in cash (machines of providers with `funding == "cash"`): what Quilt is told. Null where it is the
    # whole of `estimated_spend_cents` (every snapshot with no credits spend, and every one from before 2026-11-26).
    cash_spend_cents: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)

    @property
    def cash_cents(self) -> int:
        """The spend Quilt hears of."""
        return self.estimated_spend_cents if self.cash_spend_cents is None else self.cash_spend_cents

    source: Mapped[SpendSource] = mapped_column(pg_enum(SpendSource, name="spend_source"), nullable=False)
    # Set in Python, not by the server default alone: Postgres `now()` is frozen for the whole transaction, so snapshots
    # written together (as the reconciler does) would tie and "latest" would be arbitrary.
    taken_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), server_default=sa.func.now()
    )

    project: Mapped[Project] = relationship(back_populates="spend_snapshots")

    def __repr__(self) -> str:
        return f"<SpendSnapshot project_id={self.project_id} estimated_spend_cents={self.estimated_spend_cents}>"
