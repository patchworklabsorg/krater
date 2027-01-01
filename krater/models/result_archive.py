"""ResultArchive: the staff-only copy of a completed project's results (`krater.services.result_archive`,
docs/compute/result-archive.md), and the files in it."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.enums import ResultArchiveState, pg_enum
from krater.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.project import Project


class ResultArchive(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One per completed project. Written when its completion is approved, so a row also means the team is told that
    staff keep its results. A completed project without one is deleted on its date, as before."""

    __tablename__ = "result_archives"

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, unique=True
    )
    state: Mapped[ResultArchiveState] = mapped_column(
        pg_enum(ResultArchiveState, name="result_archive_state"),
        nullable=False,
        default=ResultArchiveState.PENDING,
        server_default=ResultArchiveState.PENDING.value,
    )
    # An admin's answer for a project over the size cap: keep everything anyway, or only the runs marked final.
    allow_over_cap: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    final_runs_only: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # What the results came to when they were last measured, for the admin deciding.
    measured_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    removed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # What Stash has of this archive (`krater.stash.results`), and the retries. Only that module writes them.
    stash_record: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    stash_attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    stash_next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    stash_last_error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)

    project: Mapped[Project] = relationship()

    def __repr__(self) -> str:
        return f"<ResultArchive project_id={self.project_id} state={self.state.value}>"


class ResultArchiveFile(UUIDPrimaryKeyMixin, Base):
    """One file, written once its copy is checked: only then may the original be deleted."""

    __tablename__ = "result_archive_files"
    __table_args__ = (sa.UniqueConstraint("archive_id", "name", name="uq_result_archive_files_archive_id_name"),)

    archive_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("result_archives.id"), nullable=False
    )
    # The path under the project's prefix it came from: `jobs/<job>/outputs/model.pt`, `inputs/code/<hash>/train.py`.
    name: Mapped[str] = mapped_column(sa.String(1024), nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    archived_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
