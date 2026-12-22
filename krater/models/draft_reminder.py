"""DraftReminder: one weekly reminder to a team about its unsubmitted draft (`krater.services.draft_reminders`).

The row is committed before the first message goes out, so a crash or a retry can lose a message but never send one
twice. `delivered` counts the messages Slack then took; Krater keeps no list of who got one."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base
from krater.models.mixins import CreatedAtMixin, UUIDPrimaryKeyMixin


class DraftReminder(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "draft_reminders"
    __table_args__ = (
        # Two runs at once can't both send a draft's second reminder.
        sa.UniqueConstraint("revision_id", "number", name="uq_draft_reminders_revision_id_number"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, index=True
    )
    #: The draft: a rejection opens a new one, which gets its own reminders.
    revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("project_revisions.id"), nullable=False
    )
    number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    delivered: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
