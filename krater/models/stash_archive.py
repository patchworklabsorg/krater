"""StashArchive: one URL of a submission that Krater asks Stash (the Patchwork archive) to keep a copy of.

A row is written in the same transaction as the submission that carries the URL, and the worker sends the
request later (`krater.stash.sender`). One row per project and URL: Stash is idempotent on the same
submission and URL, so a resubmission with the same link adds nothing. See `docs/stash-integration.md`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, ClassVar

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, declared_attr, mapped_column, relationship

from krater.db import Base
from krater.models.enums import StashArchiveState, pg_enum
from krater.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.project import Project

#: The archive statuses that mean "nothing more will change": Stash's `done`, `partial` and `failed`, and
#: Krater's own `missing`, set when Stash answers 404 (an admin deleted the archive). See `docs/stash-integration.md`.
FINAL_ARCHIVE_STATUSES = frozenset({"done", "partial", "failed", "missing"})

#: The problem codes the member who submitted the link can act on. The others are Stash's or the site's.
SUBMITTER_PROBLEM_CODES = frozenset({"not_public", "not_found"})


class StashRequestMixin:
    """The columns of one archive Krater asks Stash for: the request, its retries and what Stash answered. The sender
    (`krater.stash.sender`) treats every table with them alike."""

    # The order rows were written in: rows of one transaction share `created_at`, so the sender and the page
    # order by this instead (as `quilt_outbox.seq`).
    seq: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(always=True), nullable=False, unique=True)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, index=True
    )
    url: Mapped[str] = mapped_column(sa.String(2048), nullable=False)
    state: Mapped[StashArchiveState] = mapped_column(
        pg_enum(StashArchiveState, name="stash_archive_state"),
        nullable=False,
        default=StashArchiveState.PENDING,
        server_default=StashArchiveState.PENDING.value,
    )
    # What Stash answered: its archive id (`arc_...`), the page a reviewer opens, and the archive's own status
    # (`queued`, `running`, `done`, `partial`, `failed`), refreshed by the worker until it is final.
    archive_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    page_url: Mapped[str | None] = mapped_column(sa.String(2048), nullable=True)
    archive_status: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    archive_completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Stash's `problem` for a `partial` or `failed` archive: the failed capture that matters most to the
    # submitter. `problem_code` is one of Stash's error codes (`not_public`, `not_found`, `blocked`, `too_large`,
    # `timeout`, `tool_failed`, `unexpected`), `problem_hint` the sentence for a person, `problem_message` the
    # detail for whoever debugs. All null while nothing has failed.
    problem_code: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    problem_hint: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    problem_message: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # An event from Stash names this archive (`krater.services.stash_events`): read it back from this time on, also
    # when its status is final, because an archive can run again. Null: no event waits.
    refresh_due_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    requested_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When the sender first asked Stash, for the backlog alert (`krater.services.ops_alerts`).
    first_attempted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    # `None` means "send it on the next run". Set after a failed attempt, for the backoff.
    next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The HTTP status of the last attempt (`None`: no attempt yet, or no answer).
    last_status: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)

    @declared_attr
    def project(cls) -> Mapped[Project]:
        return relationship(foreign_keys=[cls.project_id])

    @property
    def archive_final(self) -> bool:
        """Whether Stash has finished with the archive (no more status changes to fetch)."""
        return self.archive_status in FINAL_ARCHIVE_STATUSES

    @property
    def submitter_can_fix(self) -> bool:
        """Whether the problem is one the member can fix: a private source, or a link that leads nowhere."""
        return self.problem_code in SUBMITTER_PROBLEM_CODES


class StashArchive(StashRequestMixin, UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "stash_archives"
    __table_args__ = (
        sa.UniqueConstraint("project_id", "url", name="uq_stash_archives_project_id_url"),
        sa.Index("ix_stash_archives_state_seq", "state", "seq"),
    )

    # The revision whose submission first carried the URL, for the page. Null when the revision is gone.
    revision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("project_revisions.id"), nullable=True
    )
    # Where the URL came from: a field of the submission (`repo_url`, `demo_url`, `links`), a link inside its write-up
    # (`write_up`; older rows may name another answer, such as `experience`), or a progress update (`update`). See
    # `stash_archives`.
    source: Mapped[str] = mapped_column(sa.String(32), nullable=False)

    @property
    def submission(self) -> str:
        """The `reference.submission` of the request, which makes it idempotent in Stash: the project and the revision
        that carries the URL, so a resubmission after a failed archive gets a new archive, not the failed one again
        (`stash_archives.sync_project`)."""
        return f"{self.project_id}/{self.revision_id}" if self.revision_id is not None else str(self.project_id)

    def __repr__(self) -> str:
        return f"<StashArchive project_id={self.project_id} url={self.url!r} state={self.state.value}>"


class StashLastArchive(StashRequestMixin, UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The archive Krater asks Stash for after it stops a follow (`StashFollow`), so a push that the follow had not
    archived yet is not lost. One row for each stop Stash took, written in the transaction that records the stop. A
    table of its own, because `stash_archives` has one row per project and URL, and that row keeps the copy of what was
    submitted."""

    __tablename__ = "stash_last_archives"
    __table_args__ = (sa.Index("ix_stash_last_archives_state_seq", "state", "seq"),)

    # Always the project's repository, of no revision: the request names it as the follow does.
    source: ClassVar[str] = "repo_url"
    revision_id: ClassVar[None] = None

    @property
    def submission(self) -> str:
        """The `reference.submission` of the request. This row's own id: a retry gets the same archive from Stash, and
        the next stop of the same follow gets a new one."""
        return f"{self.project_id}/stop/{self.id}"

    def __repr__(self) -> str:
        return f"<StashLastArchive project_id={self.project_id} url={self.url!r} state={self.state.value}>"


class StashOutputArchive(StashRequestMixin, UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The archive Krater asks Stash for when an update lists published work (`ProjectUpdate.links`): a dataset, a
    model, a demo. One row per update and URL, so work that changes gets a new copy each time an update lists it. A
    table of its own, because `stash_archives` has one row per project and URL."""

    __tablename__ = "stash_output_archives"
    __table_args__ = (
        sa.UniqueConstraint("update_id", "url", name="uq_stash_output_archives_update_id_url"),
        sa.Index("ix_stash_output_archives_state_seq", "state", "seq"),
    )

    source: ClassVar[str] = "output"
    revision_id: ClassVar[None] = None

    update_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("project_updates.id"), nullable=False
    )

    @property
    def submission(self) -> str:
        """The `reference.submission` of the request: a retry gets the same archive from Stash, and the next update
        that lists the URL gets a new one."""
        return f"{self.project_id}/update/{self.update_id}"

    def __repr__(self) -> str:
        return f"<StashOutputArchive project_id={self.project_id} url={self.url!r} state={self.state.value}>"
