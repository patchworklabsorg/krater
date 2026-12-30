"""StoredModel: the weights of a model that jobs name (`krater.services.job_models`, docs/compute/models.md).

One row per public model on Hugging Face and version, shared by all projects: Krater fetches it once. Or one per folder
of a project's inputs, for that project only. Then the files stay where they are, and Krater only knows what is in them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base
from krater.models.mixins import UUIDPrimaryKeyMixin

MODEL_PENDING = "pending"
MODEL_READY = "ready"
MODEL_FAILED = "failed"
#: Its files made room for another model's. A job that names it has it fetched again.
MODEL_REMOVED = "removed"
MODEL_STATES = (MODEL_PENDING, MODEL_READY, MODEL_FAILED, MODEL_REMOVED)


class StoredModel(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "stored_models"
    __table_args__ = (sa.CheckConstraint(f"state IN {MODEL_STATES}", name="state"),)

    # What makes it this one: repository, commit and the one file, or project, folder and what is in it.
    source: Mapped[str] = mapped_column(sa.String(700), nullable=False, unique=True)
    # What people call it: `owner/name`, or the folder.
    name: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    repo: Mapped[str | None] = mapped_column(sa.String(200), nullable=True)
    revision: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    license: Mapped[str | None] = mapped_column(sa.String(100), nullable=True)
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=True, index=True
    )
    # Its files: `{"name", "size", "sha256"}`, the last only from Hugging Face. One that is stored in parts, each an
    # object of its own, has their size too: `part_bytes` (`StoredModelPart`).
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    # The files that are stored whole, with their pieces: `{name: [piece, ...]}` (`krater.compute.model_layout`).
    done: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    total_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    fetched_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    # When some of it last came, or its fetch began: one that runs without this moving has hung
    # (`krater.services.ops_alerts`). Null: none began.
    progress_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When all of it will have come, going by how fast it comes. Null: that isn't known, or it isn't coming now.
    expected_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # How many layers it has, once known. Null: it can't be split by layers.
    layers: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)

    # The manifest has the sums of its large files' blocks, so the machines of a site can pass it on to each other.
    block_sums: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())

    state: Mapped[str] = mapped_column(sa.String(16), nullable=False, default=MODEL_PENDING)
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    next_try_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Why it failed or waits. Its jobs' teams read it.
    error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When a job last named it or started with it: the one unused for longest makes room first.
    used_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)

    @property
    def ready(self) -> bool:
        return self.state == MODEL_READY

    @property
    def in_parts(self) -> bool:
        """Some of its files are stored in parts, or will be. Then its manifest is there too, before the model is."""
        return any(file.get("part_bytes") for file in self.files)

    @property
    def arriving(self) -> bool:
        """Machines can begin to get it: its small files are stored, and the large ones come part by part."""
        return self.state == MODEL_PENDING and self.in_parts

    @property
    def prefix(self) -> str:
        """Where its own files are in the compute bucket."""
        return f"models/{self.id}/"

    @property
    def manifest_key(self) -> str:
        return f"{self.prefix}manifest.json"

    def __repr__(self) -> str:
        return f"<StoredModel {self.id} {self.state}>"


class StoredModelPart(Base):
    """One part of a model's file, stored whole as `krater.compute.model_parts.key`. A file's parts come in order."""

    __tablename__ = "stored_model_parts"

    model_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("stored_models.id", ondelete="CASCADE"), primary_key=True
    )
    #: `krater.compute.model_layout.file_id`, as the manifest has it.
    file_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    number: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    #: The sums of its blocks of `model_layout.SUM_BLOCK` bytes.
    blocks: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
