"""ImageCopy: Patchwork's private copy of one Docker image that a project's job named (`krater.compute.image_copy`,
docs/compute/images.md "Private pulls").

One row per project and source digest, as `ImageImport` is for a SIF, and never shared between projects: an image can
hold a project's private keys. A row of its own, since a job on a Docker provider and one on a provider that runs SIF
files wait for, and fail with, different work.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base
from krater.models.image_import import IMPORT_PENDING, IMPORT_READY, IMPORT_STATES
from krater.models.mixins import UUIDPrimaryKeyMixin


class ImageCopy(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "image_copies"
    __table_args__ = (
        sa.CheckConstraint(f"state IN {IMPORT_STATES}", name="state"),
        sa.UniqueConstraint("project_id", "source_digest"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False)
    source_digest: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    source_image: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    state: Mapped[str] = mapped_column(sa.String(16), nullable=False, default=IMPORT_PENDING)
    # Set once ready: exactly what a machine may pull, by digest: each manifest's media type and each blob's size.
    # They are stored under `krater.compute.image_copy.blob_key`.
    # Once failed, `blobs` is empty when the parts it did store are deleted.
    manifests: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    blobs: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # As on `ImageImport`.
    error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    next_try_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    no_room: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    @property
    def ready(self) -> bool:
        return self.state == IMPORT_READY

    def __repr__(self) -> str:
        return f"<ImageCopy {self.source_digest} {self.state}>"
