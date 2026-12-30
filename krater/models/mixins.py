"""Small mixins shared by every model: UUID primary keys and server-defaulted timestamps."""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column


class UUIDPrimaryKeyMixin:
    """A `uuid.uuid4`-generated primary key, safe to expose in URLs."""

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


class CreatedAtMixin:
    """A timezone-aware `created_at`, defaulted on the server so it's set even on bulk inserts. Postgres `now()` is the
    same for a whole transaction: rows that need an order within one get a time from Python
    (`SpendSnapshot.taken_at`)."""

    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class TimestampMixin(CreatedAtMixin):
    """`created_at` plus a `updated_at` that the server refreshes on every update."""

    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        onupdate=sa.func.now(),
    )


class SignedSifMixin:
    """A row with the `sif_sha256` of a stored SIF that Krater may sign (`krater.compute.image_signing`)."""

    #: The id of the key (`krater.signing_keys.key_id`) that signed the file whose sha256 is `signed_sha256`. Both,
    #: because a release from before signing writes a new `sif_sha256` and leaves these alone.
    signing_key: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    signed_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)

    @property
    def signed_by(self) -> str | None:
        """The id of the key that the stored file is signed with. None: it isn't signed."""
        return self.signing_key if self.sif_sha256 is not None and self.signed_sha256 == self.sif_sha256 else None


class OwnSifMixin(SignedSifMixin):
    """The same for a SIF that its team made. Signing changes the file, and so its sha256."""

    #: The sha256 that the file had before Krater first signed it.
    unsigned_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)

    @hybrid_property
    def team_sha256(self) -> str | None:
        """The sha256 that the team knows the file by, and that its scan has. `sif_sha256` is that of the stored one."""
        return self.unsigned_sha256 or self.sif_sha256

    @team_sha256.inplace.expression
    @classmethod
    def _team_sha256(cls) -> sa.ColumnElement[str | None]:
        return sa.func.coalesce(cls.unsigned_sha256, cls.sif_sha256)
