"""PastProject: a Project Ganymede project finished before Krater existed, for the public gallery. An admin adds it, or
someone who built it does and an admin publishes it.

It never had a proposal, a budget or compute here, so it isn't a `Project`. `krater.services.past_projects` owns it."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.mixins import CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.user import User


def _strings() -> Mapped[list[str]]:
    return mapped_column(ARRAY(sa.String), nullable=False, default=list, server_default="{}")


class PastProject(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "past_projects"

    title: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    summary: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    # Markdown, as a completed project's final write-up is.
    write_up: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    demo_url: Mapped[str | None] = mapped_column(sa.String(2048), nullable=True)
    repo_url: Mapped[str | None] = mapped_column(sa.String(2048), nullable=True)
    tags: Mapped[list[str]] = _strings()
    # As on a completion revision: at most one primary image, and the images the write-up shows.
    screenshot_keys: Mapped[list[str]] = _strings()
    image_keys: Mapped[list[str]] = _strings()
    # The month it finished (its first day), if known.
    finished_on: Mapped[date | None] = mapped_column(sa.Date, nullable=True)
    # Patchwork IDs: the gallery names these people as Weave does, under the setting for members under 18.
    credit_subs: Mapped[list[str]] = _strings()
    # Names as they should be shown, of people without a Patchwork account: the one place Krater stores a name
    # (docs/weave-integration.md "Member data"). `names_confirmed`: whoever wrote it confirmed they agreed to be named.
    credit_names: Mapped[list[str]] = _strings()
    names_confirmed: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # Set while it waits for an admin.
    submitted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # What the admin who last sent it back asked for.
    review_note: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # Null while only admins and whoever added it see it.
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    created_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False, index=True
    )

    created_by: Mapped[User] = relationship()


class PastProjectInvite(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A member an admin invited to add projects they finished before Krater. Withdrawing it deletes the row."""

    __tablename__ = "past_project_invites"

    weave_sub: Mapped[str] = mapped_column(sa.String(64), nullable=False, unique=True)
    invited_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
