"""Project: a proposal, its lifecycle status, and pointers back at its revisions."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.enums import FundingHold, ProjectStatus, pg_enum
from krater.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.budget_entry import BudgetEntry
    from krater.models.project_member import ProjectMember
    from krater.models.project_revision import ProjectRevision
    from krater.models.spend_snapshot import SpendSnapshot
    from krater.models.user import User


class Project(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "projects"
    __table_args__ = (
        # One test project per admin, so two clicks at once can't make (and fund) two.
        sa.Index(
            "uq_projects_admin_test_submitter_id",
            "submitter_id",
            unique=True,
            postgresql_where=sa.text("admin_test"),
        ),
    )

    title: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    submitter_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False, index=True
    )
    status: Mapped[ProjectStatus] = mapped_column(
        pg_enum(ProjectStatus, name="project_status"),
        nullable=False,
        default=ProjectStatus.DRAFT,
        server_default=ProjectStatus.DRAFT.value,
    )
    # `current_revision_id`/`approved_revision_id` point at `project_revisions`, which itself has a
    # non-nullable FK back to `projects`. That's a genuine circular dependency between the two tables,
    # so these two are added via ALTER TABLE (`use_alter=True`) after both tables exist, and the
    # matching relationships below use `post_update=True` so the ORM sets them with a separate UPDATE
    # after both rows are inserted rather than during the INSERT itself.
    current_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("project_revisions.id", use_alter=True),
        nullable=True,
    )
    approved_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("project_revisions.id", use_alter=True),
        nullable=True,
    )
    repo_url: Mapped[str | None] = mapped_column(sa.String(2048), nullable=True)
    # When the project became `completed` or `withdrawn`; its Slack channels are archived a week after
    # (`krater.services.slack_notify.ARCHIVE_AFTER`). Null while it's open, and for projects finished before this.
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When its checkpoints and outputs in Krater's storage are deleted: set once, when it finishes, from the
    # `finished_files_days` setting then, and told to the team in its channel. Null: never (it isn't finished, the
    # setting was 0, or it finished before Krater deleted files). `files_deleted_at` is when that was done.
    files_delete_on: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    files_deleted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    slack_channel_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    # Set once the channel has been archived (a week after `finished_at`; see `krater.services.slack_notify`).
    # `slack_channel_id` is kept even after archiving, so the project page can still link to it.
    slack_channel_archived: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    # The reviewers-only channel (`ganymede-rev-...`): the review message with its buttons, and reviewers' own talk.
    # The team is never in it. Null for a project not submitted since it came in; its review messages are in
    # `slack_channel_id`. Kept after archiving, like `slack_channel_id`.
    slack_review_channel_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    slack_review_channel_archived: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    # This project's own hourly price cap per rented machine, set by an admin
    # (`krater.services.projects.set_hourly_cost_cap`). `None` means the global default,
    # `Settings.compute_max_hourly_cost_cents`; see `krater.services.launch_rules.hourly_cap_cents`.
    max_hourly_cost_cents: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # Approved, but its budget waits on Patchwork (funding, or a third party's review) until an admin clears this:
    # every grant is held and no compute starts meanwhile (`krater.services.funding_holds`).
    funding_hold: Mapped[FundingHold | None] = mapped_column(pg_enum(FundingHold, name="funding_hold"), nullable=True)
    # Reviewers' and admins' notes (`krater.services.reviewer_notes`); the team never sees either. The internal ones
    # stay in Krater; the ones for OSPool can go in the funder packet (`krater.services.funder_packet`).
    reviewer_notes: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    ospool_notes: Mapped[str] = mapped_column(sa.Text, nullable=False, default="", server_default="")
    # An admin's own project for test runs (`krater.services.admin_tests`): approved with no proposal, a small fixed
    # budget, and left out of the lists of members' projects.
    admin_test: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())

    submitter: Mapped[User] = relationship(foreign_keys=[submitter_id], back_populates="projects")
    current_revision: Mapped[ProjectRevision | None] = relationship(
        foreign_keys=[current_revision_id], post_update=True
    )
    approved_revision: Mapped[ProjectRevision | None] = relationship(
        foreign_keys=[approved_revision_id], post_update=True
    )
    revisions: Mapped[list[ProjectRevision]] = relationship(
        foreign_keys="ProjectRevision.project_id", back_populates="project"
    )
    budget_entries: Mapped[list[BudgetEntry]] = relationship(back_populates="project")
    spend_snapshots: Mapped[list[SpendSnapshot]] = relationship(back_populates="project")
    # The team besides the lead (`submitter`), including pending invitations; see `krater.services.teams`.
    members: Mapped[list[ProjectMember]] = relationship(
        back_populates="project", order_by="ProjectMember.created_at", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Project {self.title!r} status={self.status.value}>"
