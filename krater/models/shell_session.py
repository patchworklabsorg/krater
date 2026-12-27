"""One opening of a shell in a running job (`krater.compute.job_shell`, docs/compute/shell.md). It says who, when, how
long and how many bytes: never what was typed or shown, and no address."""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.compute_job import ComputeInstance, ComputeJob
from krater.models.mixins import UUIDPrimaryKeyMixin
from krater.models.user import User


class ComputeShellSession(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "compute_shell_sessions"
    __table_args__ = (
        sa.Index("ix_compute_shell_sessions_run_id_created_at", "run_id", "created_at"),
        # One at a time for a job, on all its machines together.
        sa.Index("uq_compute_shell_sessions_open", "run_id", unique=True, postgresql_where=sa.text("ended_at IS NULL")),
    )

    #: What people see as the job: the cluster's id for a job on several machines, else the job's.
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    #: The machine it is on.
    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("compute_jobs.id"), nullable=False)
    instance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_instances.id"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    #: Not the member who queued the job, but an admin, who then gave a reason.
    as_admin: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    #: The keys that could open it, as `SHA256:...`.
    key_fingerprints: Mapped[list[str]] = mapped_column(JSONB, nullable=False)

    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    idle_seconds: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    max_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    #: When Weave last said that this person may have it.
    checked_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)

    # Each side comes to the gateway with a ticket that works once. Krater keeps only its sha256.
    member_ticket_hash: Mapped[str | None] = mapped_column(sa.String(64), nullable=True, unique=True)
    member_ticket_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    member_joined_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    runner_ticket_hash: Mapped[str | None] = mapped_column(sa.String(64), nullable=True, unique=True)
    runner_ticket_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    runner_joined_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    end_reason: Mapped[str | None] = mapped_column(sa.String(20), nullable=True)
    ended_by_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True)
    #: From the person and to them, as the runner counted.
    bytes_in: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    bytes_out: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)

    job: Mapped[ComputeJob] = relationship()
    instance: Mapped[ComputeInstance] = relationship()
    user: Mapped[User] = relationship(foreign_keys=[user_id])

    @property
    def connected(self) -> bool:
        return self.ended_at is None and self.member_joined_at is not None and self.runner_joined_at is not None
