"""StashFollow: a project's repository that Krater asks Stash to follow, so Stash archives it again on a schedule
while the team works on it.

The services decide what Stash should do (`krater.services.stash_follows`) and write it on the row as `action`, in
the caller's transaction. The worker tells Stash later (`krater.stash.follows`). One row per project and URL: when the
repository link changes, the old row is stopped and a new row starts. See `docs/stash-integration.md` "Following the
repository".
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.enums import StashFollowAction, pg_enum
from krater.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.project import Project


class StashFollow(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "stash_follows"
    __table_args__ = (
        sa.UniqueConstraint("project_id", "url", name="uq_stash_follows_project_id_url"),
        sa.Index("ix_stash_follows_action_seq", "action", "seq"),
    )

    # The order rows were written in, for the sender (as `stash_archives.seq`).
    seq: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(always=True), nullable=False, unique=True)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, index=True
    )
    url: Mapped[str] = mapped_column(sa.String(2048), nullable=False)
    # Whether Krater wants Stash to follow the URL: true while the project is approved and this is its repository.
    wanted: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=True, server_default=sa.true())
    # What the worker still has to send: `renew` (POST) or `stop` (DELETE). Null once Stash has the news.
    action: Mapped[StashFollowAction | None] = mapped_column(
        pg_enum(StashFollowAction, name="stash_follow_action"), nullable=True
    )
    # What Stash said about the follow: its id (`fol_...`), its state (`active`, `stopped`, `ended`, or Krater's own
    # `missing` when Stash answers 404), why Stash stopped it (`requested`, `ended`, `archive_limit`), its end time,
    # how many archives it made, and its timeline page.
    follow_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    follow_state: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    archives_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    last_archive_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    timeline_url: Mapped[str | None] = mapped_column(sa.String(2048), nullable=True)
    # When Stash last accepted a `renew`, and when the worker last read the follow back.
    requested_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    refreshed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # An event from Stash names this follow (`krater.services.stash_events`): read it back from this time on. Null:
    # no event waits.
    refresh_due_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Requests for the current `action` that Stash hasn't confirmed: the worker counts one before it asks, so a
    # request on its way counts too. For the backoff. `next_attempt_at` `None` means "send it on the next run".
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    # Consecutive 200/201 answers without a follow in them (not the contract). Krater gives up after a few.
    empty_answers: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The HTTP status of the last request (`None`: none yet, or no answer).
    last_status: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)

    project: Mapped[Project] = relationship(foreign_keys=[project_id])

    @property
    def asked_without_answer(self) -> bool:
        """Whether a `renew` may have made a follow in Stash that Krater has no id for: a request went out with no
        answer yet (or a lost one), or Stash answered 200/201 without a follow in it."""
        if self.follow_id is not None:
            return False
        return (self.action is StashFollowAction.RENEW and self.attempts > 0) or self.last_status in (200, 201)

    @property
    def refused(self) -> bool:
        """Whether Stash refused the last request for good (422 or 413), and nothing else is on its way."""
        return self.action is None and self.last_status in (413, 422)

    def __repr__(self) -> str:
        action = self.action.value if self.action is not None else None
        return f"<StashFollow project_id={self.project_id} url={self.url!r} wanted={self.wanted} action={action}>"
