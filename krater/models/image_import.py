"""ImageImport: Patchwork's own copy of one image digest that a job named (`krater.compute.image_import`,
docs/compute/images.md "One image for every provider").

One row per source digest, shared by every job on that digest. The worker copies the image to Patchwork's registry
(`patchwork_ref`, pinned to the same digest) and builds a SIF from the copy (`sif_key` in the compute bucket). Jobs
run only the copy.
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base
from krater.models.mixins import UUIDPrimaryKeyMixin

#: `ImageImport.state` values.
IMPORT_PENDING = "pending"
IMPORT_READY = "ready"
IMPORT_FAILED = "failed"
IMPORT_STATES = (IMPORT_PENDING, IMPORT_READY, IMPORT_FAILED)


class ImageImport(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "image_imports"
    __table_args__ = (sa.CheckConstraint(f"state IN {IMPORT_STATES}", name="state"),)

    # The manifest digest the member's image resolved to (the multi-platform index's for one that has several).
    source_digest: Mapped[str] = mapped_column(sa.String(80), nullable=False, unique=True)
    # The reference the first job on this digest named, for admins: later jobs may name the same digest another way.
    source_image: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    state: Mapped[str] = mapped_column(sa.String(16), nullable=False, default=IMPORT_PENDING)
    # A job on a provider that runs SIF files asked for it: the import builds and stores a SIF too.
    needs_sif: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # Set once ready: the copy in Patchwork's registry (`name@sha256:...`, the same digest), and the SIF built from it.
    patchwork_ref: Mapped[str | None] = mapped_column(sa.String(500), nullable=True)
    sif_key: Mapped[str | None] = mapped_column(sa.String(300), nullable=True)
    sif_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    sif_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # Why it failed, for the member and admins.
    error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    @property
    def ready(self) -> bool:
        return self.state == IMPORT_READY

    def ready_for(self, runs_sif: bool) -> bool:
        """Ready for a provider: with the SIF, for one that runs SIF files."""
        return self.ready and (not runs_sif or self.sif_key is not None)

    def __repr__(self) -> str:
        return f"<ImageImport {self.source_digest} {self.state}>"
