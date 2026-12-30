"""Partner compute's machines and the work Krater gives them (`krater.partner`, docs/compute/partner.md).

An agent on each partner machine asks Krater for work (`krater.partner.agent`); nothing connects into the partner's
network. `PartnerMachine` is what the agent last said about its machine. `PartnerAssignment` is one job's share of a
machine: the provider's "instance", by its id. Krater's own record of the rental is the `compute_instances` row, as
for every provider.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.mixins import UUIDPrimaryKeyMixin

#: An agent that asked just before its token was approved still uses the site's once after it.
APPROVAL_GRACE = timedelta(minutes=1)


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
    #: What an agent before 1.4.0 says: free disk less room for a job on each free GPU. 0: it takes no new job.
    disk_free_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    #: The plain figures, in GB, from which Krater works out what each job needs there (`krater.partner.room.Room`):
    #: `free_gb`, `shared_gb`, `shared_left_gb` (by project), `projects_here` and `images_in_use`. Null from an older
    #: agent, and while the machine takes no new job.
    disk: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    #: Whether the partner lets Krater use it now. False takes back every job on it.
    available: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=True)
    agent_version: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    #: The ids of the keys (`krater.signing_keys.key_id`) that the machine checks each image's signature against. None:
    #: it checks no signature.
    image_keys: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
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

    @property
    def refusal_to_check(self) -> datetime | None:
        """`refused_at`, if admins should look into it. Not in the first minute of a token: there it is the machine's
        own agent, which hasn't heard of the approval yet. Anybody else who goes on with it shows after that."""
        if self.refused_at is None or self.token_at is None or self.refused_at - self.token_at < APPROVAL_GRACE:
            return None
        return self.refused_at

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

    #: Where it is, as the agent said, when it can be lent to staging (`krater.partner.loans.STATES`). Null: it can't.
    loan: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    #: The order to lend it: why, since when and until when. Null: it works here. While it is set, no job starts on it.
    lend_kind: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    lend_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    lend_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When the last order ended: staging gives the machine back soon after.
    lend_ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When its agent last said that something was on it: a job, the partner's own work or staging.
    busy_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    #: Since when it gets no cluster work, because clusters lost it again and again (`krater.compute.clusters`). An
    #: admin clears it. Other jobs still run on it.
    cluster_benched_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When an admin last cleared it, for every kind of job: losses, and jobs that failed to start there, before that no
    #: longer count (`krater.services.partner_usage.clear`).
    cluster_cleared_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: The images that are whole on its disk, by the sha256 of the file, as the agent said.
    images: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    #: The clusters whose checkpoint copies are on it, by id, as the agent said.
    clusters: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    #: How the site's other machines get models from it, and which files it has (`krater.partner.model_sharing`). It has
    #: the key for tickets and addresses of the site: for no page, log or event. Null: it passes none on.
    share: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    #: The newest reading of the machine's own use and when it was taken (`krater.compute.machine_use`); both null while
    #: the partner uses the machine and outside the site's hours.
    use: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    use_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: Whether the escape test with a shell held there (docs/compute/shell.md), as its agent last said. Only then its
    #: jobs can have one. Null: the agent is from before shells and says nothing.
    shell_proven: Mapped[bool | None] = mapped_column(sa.Boolean, nullable=True)

    @property
    def name(self) -> str:
        """`PTN-1234/m-7f3a`: what admins see, and the offer's machine id."""
        return f"{self.site_code}/{self.machine_key}"


class PartnerFileFetch(Base):
    """A machine is getting a file of a model that the site's machines share (`krater.partner.model_sharing`)."""

    __tablename__ = "partner_file_fetches"
    __table_args__ = (
        sa.UniqueConstraint("machine_id", "file_id", name="uq_partner_file_fetches_machine_file"),
        sa.Index("ix_partner_file_fetches_file_id", "file_id"),
    )

    #: Its place in the line: a machine gets the file only from one with a lower number, or from one that has it whole.
    number: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(always=False), primary_key=True)
    machine_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("partner_machines.id", ondelete="CASCADE"), nullable=False
    )
    file_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: The machine that it was sent to. Null: storage.
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("partner_machines.id", ondelete="SET NULL"), nullable=True
    )
    asked_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class PartnerMachineMetric(UUIDPrimaryKeyMixin, Base):
    """A machine's own use at one time, as its agent said (`krater.compute.machine_use`). Any figure may be missing."""

    __tablename__ = "partner_machine_metrics"
    __table_args__ = (
        sa.Index("ix_partner_machine_metrics_machine_id_sampled_at", "machine_id", "sampled_at"),
        sa.Index("ix_partner_machine_metrics_sampled_at", "sampled_at"),
    )

    machine_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("partner_machines.id", ondelete="CASCADE"), nullable=False
    )
    sampled_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    #: How long the reading's means cover.
    seconds: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    cpu_percent: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    cpu_peak_percent: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    cpu_cores: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    mem_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    mem_total_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    disk_used_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    disk_total_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    #: Bytes per second, and the network card's own speed.
    net_in_bps: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    net_out_bps: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    net_speed_bps: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    gpus: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")


class PartnerName(Base):
    """What Patchwork calls a partner, by its site code. Admins write it, and only the admin page shows it: never put
    it in a log line, an audit entry, a report, or anything a member, the public or an agent can read."""

    __tablename__ = "partner_names"

    site_code: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(80), nullable=False)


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
    #: What the agent last said: `starting`, `running`, `exited` or `interrupted`. Or what Krater made of it
    #: (`krater.partner.client.LOST`, `UNVERIFIED`).
    agent_phase: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    agent_detail: Mapped[str | None] = mapped_column(sa.String(300), nullable=True)
    agent_seen_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    running_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When Krater ended it (the provider's destroy). The agent stops it on its next poll.
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When its machine was first told that it ended, while it still had it (`PartnerClient.stopped`).
    stop_told_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    #: When its GPUs were free again: the agent's first poll after `ended_at` that no longer reports it, or at the end
    #: when nothing ran on them.
    released_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
