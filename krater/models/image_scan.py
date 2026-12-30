"""ImageScan: what the scanner found in one image of one project (`krater.compute.image_scan`, docs/compute/images.md
"Scanning"). Never what a secret says: only its type and its path.

One row per project and digest, for its private copy and its SIF alike. For a SIF built from a definition file the
digest is the file's own sha256.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base
from krater.models.mixins import UUIDPrimaryKeyMixin

#: `ImageScan.blocked` values: why no job may start on the image.
BLOCKED_PRIVATE_KEY = "private_key"
BLOCKED_VULNERABILITY = "vulnerability"
BLOCKED_REASONS = (BLOCKED_PRIVATE_KEY, BLOCKED_VULNERABILITY)


class ImageScan(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "image_scans"
    __table_args__ = (
        sa.CheckConstraint(f"blocked IN {BLOCKED_REASONS}", name="blocked"),
        sa.UniqueConstraint("project_id", "digest"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False)
    digest: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    # The last scan that finished, and the scanner's version with its database's date. Empty: no scan has finished yet.
    scanned_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    scanner: Mapped[str | None] = mapped_column(sa.String(200), nullable=True)
    # The last one that saw every layer, as a private copy needs: a SIF doesn't have what a later layer deleted.
    layers_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # As in `krater.compute.image_scanner.Findings`.
    secrets: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    vulnerabilities: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    left_out: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    # What the last scan, or an admin's override, came to with the settings of that time. It says what is news, and
    # gives `/admin/images` its order. Whether jobs may run now is `image_scan.why_blocked`.
    blocked: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    # When a scan blocked an image that jobs could run or had run, or found a key in a blocked one. The admin alert is
    # about these.
    blocked_later_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The vulnerabilities an admin allowed, each "id package", with who and why. One found later is not among them.
    allowed: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    allowed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True
    )
    allowed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    allowed_reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # Of a stored image: the tries since the last scan that finished, and when to try again.
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    tried_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    next_try_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The last of these tries ended: jobs on an image that was never scanned fail.
    gave_up: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # The worker's disk has no room for the scan. That is no failed try.
    no_room: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # Why the last try didn't finish, for admins. Krater's own words, with nothing from the image.
    error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # The `error` that opened the admin alert, so that the next tries don't send the same one again.
    reported: Mapped[str | None] = mapped_column(sa.Text, nullable=True)

    def __repr__(self) -> str:
        return f"<ImageScan {self.digest} {self.blocked or 'not blocked'}>"
