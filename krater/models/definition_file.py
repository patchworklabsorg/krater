"""DefinitionFile and DefinitionBuild: a team's own Apptainer definition file, and the SIFs built from it
(docs/compute/definition-files.md).

A `DefinitionFile` is one version of a project's file. Its text never changes: another text is another version, with a
review of its own. A `DefinitionBuild` is one build of an approved version, with its own key, sha256 and size: the same
text can give another SIF later, so a rebuild is a new row and never replaces one that a job runs.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.mixins import OwnSifMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.project import Project

#: `DefinitionFile.state` values.
DEFINITION_PENDING = "pending"
DEFINITION_APPROVED = "approved"
DEFINITION_REFUSED = "refused"
DEFINITION_REVOKED = "revoked"
DEFINITION_STATES = (DEFINITION_PENDING, DEFINITION_APPROVED, DEFINITION_REFUSED, DEFINITION_REVOKED)

#: `DefinitionBuild.state` values. `waiting`: its ticket is open and nothing is uploaded. `uploaded`: the file is in
#: the bucket and the worker hasn't checked it yet.
BUILD_WAITING = "waiting"
BUILD_UPLOADED = "uploaded"
BUILD_READY = "ready"
BUILD_FAILED = "failed"
BUILD_STATES = (BUILD_WAITING, BUILD_UPLOADED, BUILD_READY, BUILD_FAILED)
#: The folder of a project's built files, under its images. Only a `DefinitionBuild` may name a file in it.
BUILT_FOLDER = "definitions/"
OPEN_BUILD_STATES = (BUILD_WAITING, BUILD_UPLOADED)


class DefinitionFile(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "definition_files"
    __table_args__ = (
        sa.CheckConstraint(f"state IN {DEFINITION_STATES}", name="state"),
        sa.UniqueConstraint("project_id", "version"),
        sa.Index("ix_definition_files_state", "state"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False)
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    # Of `content` as UTF-8: what was reviewed, and what the build machine checks before it builds.
    content_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    # What the reviewer should look at, found at submit (`definition_text.check`): each {"line", "message"}.
    hints: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    note: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    state: Mapped[str] = mapped_column(sa.String(16), nullable=False, default=DEFINITION_PENDING)
    submitted_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    # The last decision: approved, refused or revoked. The team sees the reason; the audit log keeps every decision.
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # A build that an admin wants and that Krater starts by itself once it can (`krater.compute.auto_build`): since
    # when, who may start it, why it waits, and when Krater last tried. All blank once it has started.
    build_wanted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    build_wanted_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True
    )
    build_wait: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    build_checked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    project: Mapped[Project] = relationship()
    builds: Mapped[list[DefinitionBuild]] = relationship(
        back_populates="definition", order_by="DefinitionBuild.created_at.desc()"
    )

    @property
    def approved(self) -> bool:
        return self.state == DEFINITION_APPROVED

    @property
    def label(self) -> str:
        """What a job on it shows as its image. The spaces keep it from ever reading as an image name to pull."""
        return f"Definition file v{self.version} (sha256 {self.content_sha256[:12]})"

    def __repr__(self) -> str:
        return f"<DefinitionFile {self.id} v{self.version} {self.state}>"


class DefinitionBuild(OwnSifMixin, UUIDPrimaryKeyMixin, Base):
    __tablename__ = "definition_builds"
    __table_args__ = (
        sa.CheckConstraint(f"state IN {BUILD_STATES}", name="state"),
        # A ready build always says exactly which file it is.
        sa.CheckConstraint(
            "state <> 'ready' OR (sif_key IS NOT NULL AND sif_sha256 IS NOT NULL AND sif_bytes IS NOT NULL)",
            name="ready_has_sif",
        ),
        sa.Index("ix_definition_builds_state", "state"),
        # One open build per file at a time.
        sa.Index(
            "uq_definition_builds_open",
            "definition_id",
            unique=True,
            postgresql_where=sa.text("state IN ('waiting', 'uploaded')"),
        ),
    )

    definition_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("definition_files.id"), nullable=False, index=True
    )
    state: Mapped[str] = mapped_column(sa.String(16), nullable=False, default=BUILD_WAITING)
    # The build machine's ticket (`krater.compute.definition_build`): only its hash, gone when the build fails. After
    # the upload it opens nothing, and stays so that Krater can answer a repeated `complete`.
    ticket_hash: Mapped[str | None] = mapped_column(sa.String(64), nullable=True, unique=True)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    # The builder's own name for the machine, for one that Krater started.
    builder_ref: Mapped[str | None] = mapped_column(sa.String(200), nullable=True)
    # Krater rents the machine itself (`krater.compute.auto_build`). The rest of this block is for such a build only.
    auto: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # How many machines it needed: one more for each that was lost.
    attempt: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1, server_default="1")
    # What the machine said last, one of `auto_build.STAGES`, or why there is no machine; and since when.
    stage: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    stage_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # What Krater rented (`providers.BuildOffer.id`), and the offers that had no machine: {"id", "at"}.
    offer: Mapped[str | None] = mapped_column(sa.String(100), nullable=True)
    unavailable: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # Krater's own estimate of the bill, for the monthly limit: the machine's price, until when it is counted (blank
    # with no machine), and the total of every attempt.
    hourly_microusd: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    transfer_microusd_per_gb: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    accrued_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    cost_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    # The upload in progress: storage's id for it, and the size the build machine said the file has.
    upload_id: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    upload_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # Set once ready: the SIF's key in the compute bucket, and the sha256 and size Krater read from the stored file.
    sif_key: Mapped[str | None] = mapped_column(sa.String(300), nullable=True)
    sif_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    sif_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # Why it failed, in Krater's own words: nothing the build machine says is kept.
    error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    started_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    definition: Mapped[DefinitionFile] = relationship(back_populates="builds")

    @property
    def ready(self) -> bool:
        return self.state == BUILD_READY

    @property
    def open(self) -> bool:
        return self.state in OPEN_BUILD_STATES

    def __repr__(self) -> str:
        return f"<DefinitionBuild {self.id} {self.state}>"
