"""ImageImport: the SIF built from one image digest that a project's job named (`krater.compute.image_import`,
docs/compute/images.md "One image for every provider").

One row per project and source digest, shared by the project's jobs on that digest and by no other project: an image
can hold a project's private keys. The SIF is in the compute bucket, which is private.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, validates

from krater.db import Base
from krater.models.definition_file import BUILT_FOLDER
from krater.models.mixins import SignedSifMixin, UUIDPrimaryKeyMixin
from krater.models.sif_upload import UPLOADS_FOLDER

#: `ImageImport.state` values.
IMPORT_PENDING = "pending"
IMPORT_READY = "ready"
IMPORT_FAILED = "failed"
IMPORT_STATES = (IMPORT_PENDING, IMPORT_READY, IMPORT_FAILED)
#: `error` of a failed `ImageImport` or `ImageCopy` that didn't fail: its project finished, and its files went with the
#: project's (`krater.compute.image_cleanup`). Not a state of its own: the release before this one must read the row
#: too, and make the image again for a new job.
FILES_DELETED = "The project finished, so Krater deleted this image. A new job makes it again."


class ImageImport(SignedSifMixin, UUIDPrimaryKeyMixin, Base):
    __tablename__ = "image_imports"
    __table_args__ = (
        sa.CheckConstraint(f"state IN {IMPORT_STATES}", name="state"),
        sa.UniqueConstraint("project_id", "source_digest"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False)
    # The manifest digest the member's image resolved to (the multi-platform index's for one that has several).
    source_digest: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    # The reference the first job on this digest named: later jobs may name the same digest another way.
    source_image: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    state: Mapped[str] = mapped_column(sa.String(16), nullable=False, default=IMPORT_PENDING)
    # A job on a provider that runs SIF files asked for it, so the import builds and stores a SIF. Every import today.
    needs_sif: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # Set once ready: the SIF's key in the compute bucket, and the sha256 and size of exactly the file stored there.
    # The key is empty again once the file is deleted.
    sif_key: Mapped[str | None] = mapped_column(sa.String(300), nullable=True)
    sif_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    sif_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # Why it failed, for admins: a tool's output can name hosts and images.
    error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    # After a failed try: when to try again.
    next_try_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The last try found the storage too full (`krater.compute.image_room`). It waits, and an admin alert is open.
    no_room: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # When an admin's "Try again" started, until it ends: the worker then builds this with no job waiting for it.
    retried_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    @property
    def ready(self) -> bool:
        return self.state == IMPORT_READY

    @validates("sif_key")
    def _own_file(self, _name: str, key: str | None) -> str | None:
        """One row owns a stored file: `image_cleanup` deletes the file that a failed import names, wherever it is."""
        if key is not None and (f"/{BUILT_FOLDER}" in key or f"/{UPLOADS_FOLDER}" in key):
            raise ValueError("An import can't own the file of a definition build or of a member's upload.")
        return key

    def __repr__(self) -> str:
        return f"<ImageImport {self.source_digest} {self.state}>"
