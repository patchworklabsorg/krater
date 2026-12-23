"""SifUpload: a SIF that a team uploaded for its jobs, in place of an image name (docs/compute/sif-uploads.md)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.mixins import OwnSifMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.project import Project

#: `SifUpload.state` values. `uploading`: its write addresses work. `uploaded`: the file is whole and nobody can change
#: it any more, and the worker hasn't checked it yet. `deleted`: it was ready, and its file is gone or going.
SIF_UPLOADING = "uploading"
SIF_UPLOADED = "uploaded"
SIF_READY = "ready"
SIF_FAILED = "failed"
SIF_DELETED = "deleted"
SIF_STATES = (SIF_UPLOADING, SIF_UPLOADED, SIF_READY, SIF_FAILED, SIF_DELETED)
OPEN_SIF_STATES = (SIF_UPLOADING, SIF_UPLOADED)
ENDED_SIF_STATES = (SIF_FAILED, SIF_DELETED)
#: The folder of a project's uploads, under its images. Only a `SifUpload` may name a file in it.
UPLOADS_FOLDER = "uploads/"


class SifUpload(OwnSifMixin, UUIDPrimaryKeyMixin, Base):
    __tablename__ = "sif_uploads"
    __table_args__ = (
        sa.CheckConstraint(f"state IN {SIF_STATES}", name="state"),
        # A ready one always says exactly which file it is.
        sa.CheckConstraint(
            "state <> 'ready' OR (sif_key IS NOT NULL AND sif_sha256 IS NOT NULL AND sif_bytes IS NOT NULL)",
            name="ready_has_sif",
        ),
        sa.Index("ix_sif_uploads_state", "state"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, index=True
    )
    # What the member calls it, with safe characters only (`sif_upload.clean_name`). A label: it finds no file.
    name: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    state: Mapped[str] = mapped_column(sa.String(16), nullable=False, default=SIF_UPLOADING)
    uploaded_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Storage's id for the upload in progress, and the bytes that this row takes, or may still take, in storage while
    # it has no `sif_key`: also after it ended, until the worker deleted what it left (`sif_upload.clean_up`).
    upload_id: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    upload_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # What the client says it sent. Only compared with what Krater reads, to find a file that changed on the way.
    said_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    # Set once ready: the file, and the sha256 and size Krater read from it. The last two stay when it is deleted.
    sif_key: Mapped[str | None] = mapped_column(sa.String(300), nullable=True)
    sif_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    sif_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # Why it ended, in Krater's own words: nothing from the file.
    error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)

    project: Mapped[Project] = relationship()

    @property
    def ready(self) -> bool:
        return self.state == SIF_READY

    @property
    def label(self) -> str:
        """What a job on it shows as its image. The spaces keep it from ever reading as an image name to pull."""
        return f"Uploaded SIF {self.name} (sha256 {(self.team_sha256 or '')[:12]})"

    def __repr__(self) -> str:
        return f"<SifUpload {self.id} {self.state}>"
