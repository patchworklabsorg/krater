"""ModelRequest: a project asked Krater to fetch a model before any job names it (`krater.services.model_requests`)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.mixins import UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.stored_model import StoredModel


class ModelRequest(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "model_requests"
    __table_args__ = (sa.UniqueConstraint("project_id", "model_id", name="uq_model_requests_project_model"),)

    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False)
    model_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("stored_models.id"), nullable=False, index=True
    )
    requested_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    # As the team typed it, for a job to name: `StoredModel.name` leaves the version out.
    name: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    # When it was last asked for: it counts for `model_fetch.ASKED_FOR` from here.
    requested_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    # The team took it back.
    cancelled_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    model: Mapped[StoredModel] = relationship()

    def __repr__(self) -> str:
        return f"<ModelRequest {self.id} {self.name}>"
