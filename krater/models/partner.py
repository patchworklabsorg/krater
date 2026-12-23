"""Partner compute's machines and the work Krater gives them (`krater.partner`, docs/compute/partner.md).

An agent on each partner machine asks Krater for work (`krater.partner.agent`); nothing connects into the partner's
network. `PartnerMachine` is what the agent last said about its machine. `PartnerAssignment` is one job's share of a
machine: the provider's "instance", by its id. Krater's own record of the rental is the `compute_instances` row, as
for every provider.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.mixins import UUIDPrimaryKeyMixin


class PartnerMachine(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "partner_machines"
    __table_args__ = (
        sa.UniqueConstraint("site_code", "machine_key", name="uq_partner_machines_site_machine"),
        sa.UniqueConstraint("token_sha256", name="uq_partner_machines_token_sha256"),
    )

    #: The site's `PTN-` code (`krater.partner.sites`).
    site_code: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    #: The agent's own name for its machine: an opaque id, never a host name.
    machine_key: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: The GPU model, as Krater spells it (`krater.providers.gpus`), or as the agent said when Krater doesn't know it.
    gpu_name: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    num_gpus: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    gpu_ram_mb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    #: The newest CUDA version the machine's driver supports, as the agent said ("12.4").
    cuda: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    disk_free_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    #: Whether the partner lets Krater use it now. False takes back every job on it.
    available: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=True)
    agent_version: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    #: The sha256 of the machine's own token (`krater.partner.machine_tokens`). The machine makes the token; Krater
    #: never sees it before the machine signs in with it.
    token_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    token_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: The token the machine asks for, while that waits for an admin.
    asked_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    asked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: The last token that an admin cancelled: it never works again.
    cancelled_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    #: When somebody last used the site's token for this machine although it has its own.
    refused_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: The machine is from before machines had tokens: it may use the site's until it asks for its own, which it then
    #: gets at once. Nothing sets this again.
    site_token_ok: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())

    @hybrid_property
    def trusted(self) -> bool:
        """Whether Krater gives the machine jobs: it has its own token, or is one that may still use the site's."""
        return self.token_sha256 is not None or self.site_token_ok

    @trusted.inplace.expression
    @classmethod
    def _trusted(cls) -> sa.ColumnElement[bool]:
        return sa.or_(cls.token_sha256.is_not(None), cls.site_token_ok)

    @property
    def name(self) -> str:
        """`PTN-1234/m-7f3a`: what admins see, and the offer's machine id."""
        return f"{self.site_code}/{self.machine_key}"


class PartnerAssignment(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "partner_assignments"
    __table_args__ = (
        sa.Index("ix_partner_assignments_live", "machine_id", postgresql_where=sa.text("ended_at IS NULL")),
    )

    machine_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("partner_machines.id", ondelete="CASCADE"), nullable=False
    )
    machine: Mapped[PartnerMachine] = relationship(lazy="joined")
    label: Mapped[str] = mapped_column(sa.String(128), nullable=False, unique=True)
    #: Which of the machine's GPUs it has, by index (the agent sets `CUDA_VISIBLE_DEVICES`).
    gpu_indexes: Mapped[list[int]] = mapped_column(JSONB, nullable=False)
    disk_gb: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: What to run (`krater.providers.Launch`): project, image, bootstrap, box, the runner's checksum, and the SIF's
    #: storage key, checksum and size (never a link to it: `krater.partner.agent`). The environment, which holds the
    #: runner's token, is kept apart in `launch_env` and dropped once the agent has it.
    launch: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    launch_env: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: What the agent last said: `starting`, `running`, `exited` or `interrupted`.
    agent_phase: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    agent_detail: Mapped[str | None] = mapped_column(sa.String(300), nullable=True)
    agent_seen_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    running_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When Krater ended it (the provider's destroy). The agent stops it on its next poll.
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When its GPUs were free again: the agent's first poll after `ended_at` that no longer reports it, or at the end
    #: when nothing ran on them.
    released_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
