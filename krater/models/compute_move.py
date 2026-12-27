"""A move of a running job to another machine that a person asked for (`krater.compute.moves`)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.compute_job import ComputeInstance, ComputeJob

#: No machine is held yet.
MOVE_WAITING = "waiting"
#: `target_machine` is held for the job, and gets its image.
MOVE_HOLDING = "holding"
#: The job's runner was asked to upload its checkpoints.
MOVE_SAVING = "saving"
#: The job gave up its old machine and starts on the new one once the old one has stopped.
MOVE_SWITCHING = "switching"
#: The end: the job has left its old machine, or it stays there.
MOVE_DONE = "done"
MOVE_CALLED_OFF = "called_off"


class ComputeMove(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One request to move a job. Its rows alone say how far it is, so a worker that restarts goes on from them."""

    __tablename__ = "compute_moves"
    __table_args__ = (
        # One at a time for a job, also when two people click at once.
        sa.Index("uq_compute_moves_open", "job_id", unique=True, postgresql_where=sa.text("ended_at IS NULL")),
        sa.Index("ix_compute_moves_job_id", "job_id"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("compute_jobs.id"), nullable=False)
    #: The machine that it leaves.
    from_instance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_instances.id"), nullable=False
    )
    requested_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    #: An admin asked: it gets its machine before the queued jobs.
    by_admin: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    #: Wait until a machine is free, instead of calling the move off when none is.
    waits: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    state: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    # Machine ids of the provider. They name a partner's machines: for admins only, never in an event or a reason.
    chosen_machine: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)  # the one an admin asked for
    target_machine: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    held_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When the runner was asked to save, and when it was first told so: only a save after that counts.
    save_asked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    save_told_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When the job gave up its old machine.
    left_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: How it ended, as the team reads it.
    outcome: Mapped[str | None] = mapped_column(sa.Text, nullable=True)

    job: Mapped[ComputeJob] = relationship()
    from_instance: Mapped[ComputeInstance] = relationship()

    def __repr__(self) -> str:
        return f"<ComputeMove job={self.job_id} {self.state}>"
