"""Krater Compute's policy numbers: global defaults (`ComputeSettings`, one row) and per-project overrides
(`ProjectComputeSettings`, every column nullable: `None` means "use the global default").

Admins edit both on `/admin/compute`; `krater.services.compute_settings` owns the defaults, the bounds and the
resolution of a project's effective policy. Every change writes an `AuditEvent`.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base

#: The one `ComputeSettings` row's id.
GLOBAL_ID = 1


class ComputeSettings(Base):
    """The global defaults. Exactly one row (`id = 1`), seeded by the migration."""

    __tablename__ = "compute_settings"
    __table_args__ = (sa.CheckConstraint(f"id = {GLOBAL_ID}", name="singleton"),)

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, default=GLOBAL_ID)
    # Minimum Vast host reliability, in basis points (9500 = 0.95).
    reliability_floor_bp: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # Krater bids an offer's min_bid plus this percent, never above the job's max price.
    bid_margin_percent: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # A paused (outbid) job waits this long before Krater raises its bid...
    pause_grace_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # ...and is moved to another machine if still paused after this long.
    move_after_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # A box with no GPU/CPU use and no open session for this long is stopped...
    box_idle_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # ...and destroyed after being stopped this long.
    box_destroy_hours: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # Admins are alerted when Vast's hourly charges differ from Krater's estimate by more than this percent.
    reconcile_alert_percent: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # A running machine whose runner hasn't started within this long is destroyed (the image can't run it)...
    runner_start_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # ...and one whose runner stops sending heartbeats for this long.
    heartbeat_timeout_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # A runner that can't reach Krater for this long stops its own machine (keeping its disk).
    runner_self_stop_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # Checkpoints and outputs a project's machines may keep in Krater's storage, in GB.
    storage_quota_gb: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    box_sync_deadline_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    box_resume_timeout_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # Krater rents no host charging more than this per GB of data into or out of the machine (each way), in
    # micro-dollars per GB (20000 = $0.02/GB = $20 per TB). Vast bills transfer per GB on top of the hourly cost.
    transfer_cap_microusd_per_gb: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # Members are warned when a job's transfer could cost (their estimate at the cap) or has cost (Vast's charges)
    # this percent of the project's budget.
    transfer_warn_percent: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # The most machines one project may have running (or starting, or outbid) at once. A stopped box doesn't count.
    max_machines: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="4")
    # A batch job whose GPU stays nearly unused this long gets one warning in its project's channel. 0 = never.
    job_idle_warn_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="30")

    # -- Organization-wide (no per-project override) --
    # Krater's spend across every project in a UTC day / calendar month (UTC), past which the scheduler stops all
    # compute until the period rolls over or an admin raises the cap. 0 = no cap. Off by default.
    org_daily_cap_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0")
    org_monthly_cap_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0")
    # Admins are alerted when the provider account's credit falls under this. 0 = no alert. Off by default.
    credit_alert_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0")
    # A finished (completed or withdrawn) project's checkpoints and outputs are deleted this many days after it
    # finished; the date is fixed when it finishes (`Project.files_delete_on`). 0 = kept.
    finished_files_days: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="30")
    # Krater rents nothing new while the provider account's credit wouldn't cover this many hours of every machine
    # it holds plus the new one. 0 = off (the default: the credit reading isn't confirmed against Vast yet).
    credit_reserve_hours: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0")
    # Message a job's submitter in Slack when it ends: 0 = never (the default), 1 = when it fails, 2 = always.
    dm_job_endings: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0")
    # Krater's price for one CPU core for an hour, in micro-dollars: what the application form prices a CPU-only
    # estimate at (cores x instances x hours x this). 0 = Krater's default (`pricing.DEFAULT_CPU_CORE_HOUR_MICROUSD`).
    cpu_core_hour_microusd: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0")

    # The stop switch: set while an admin has stopped all compute (`krater.services.compute_halt`).
    paused_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    paused_reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    paused_by_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True)
    # "regular" (running jobs save their checkpoints, and boxes /workspace, before their machines stop) or "emergency"
    # (everything stops at once). Null while compute runs; a stop from before the column existed counts as emergency.
    paused_mode: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    # Written by the scheduler: since when compute has been stopped (by the switch or a spending cap), and why, as
    # members read it. Null while it runs. When it clears, waiting jobs get that time back on their max wait.
    halted_since: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    halt_reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)

    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True
    )


class ProjectComputeSettings(Base):
    """One project's overrides. A row exists only once an admin has overridden something; a `None` column
    means that number follows the global default."""

    __tablename__ = "project_compute_settings"

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    reliability_floor_bp: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    bid_margin_percent: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    pause_grace_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    move_after_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    box_idle_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    box_destroy_hours: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    reconcile_alert_percent: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    runner_start_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    heartbeat_timeout_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    runner_self_stop_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    storage_quota_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    box_sync_deadline_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    box_resume_timeout_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    transfer_cap_microusd_per_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    transfer_warn_percent: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    max_machines: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    job_idle_warn_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # The providers the project's jobs may run on, by name (`krater.services.provider_settings.allowed_for`). `None`:
    # every enabled provider whose gates the project passes (a project approved before somebody had to choose). Empty:
    # nowhere, until a reviewer or admin chooses.
    allowed_providers: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # The place of the project's jobs in the queue (`krater.services.queue_priority`). Null: Normal.
    queue_priority: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    # Whether an admin lets the project's jobs run SIFs that its team uploads (`krater.compute.sif_upload`).
    sif_uploads: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Whether the project's jobs may have a shell (`krater.compute.job_shell`): yes, until an admin stops it.
    shells: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=True, server_default=sa.text("true"))

    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True
    )


#: `ComputeProviderSettings.price_multiplier_bp` at 1.00x, and its bounds (0.01x to 10x).
MULTIPLIER_ONE_BP = 10_000
MULTIPLIER_MIN_BP = 100
MULTIPLIER_MAX_BP = 100_000


class ComputeProviderSettings(Base):
    """What an admin set for one provider (`krater.providers`): its own stop switch, the multiplier its prices count
    against budgets at, and its own data transfer price cap. A provider without a row has the defaults
    (`krater.services.provider_settings`). Every change writes an `AuditEvent`."""

    __tablename__ = "compute_provider_settings"
    __table_args__ = (
        sa.CheckConstraint(
            f"price_multiplier_bp BETWEEN {MULTIPLIER_MIN_BP} AND {MULTIPLIER_MAX_BP}", name="multiplier_range"
        ),
    )

    #: The provider's registered name (`ProviderInfo.name`).
    provider: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    # The provider's own stop switch, with the global switch's modes ("regular" saves first, "emergency" doesn't).
    paused_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    paused_mode: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    paused_reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # What the provider's prices count as against a project's budget, in basis points of its own (10000 = 1.00x).
    price_multiplier_bp: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=MULTIPLIER_ONE_BP, server_default=str(MULTIPLIER_ONE_BP)
    )
    # The provider's own cap on data transfer prices, micro-dollars per GB, in place of the global one. Null: global.
    transfer_cap_microusd_per_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # How many of a project's jobs may run on it at once (a provider that bills nothing is rationed by this). Null: no
    # limit of its own.
    max_concurrent_per_project: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # What an hour of one whole machine costs a budget, micro-dollars, on a provider with a fixed price
    # (`ProviderInfo.machine_hour_microusd`). Null: that default.
    machine_hour_microusd: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # The longest max runtime a job may ask for there. Null: the provider's default (`ProviderInfo`).
    max_runtime_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # The most machines one job may have there at once (`krater.compute.clusters`). Null: no cluster jobs.
    max_cluster_machines: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # How many machines may be lent to staging at once before Krater lends no more by itself, and how many free ones it
    # keeps here (`krater.partner.loans`). Null: it lends none by itself, and `krater.partner.loans.KEEP`.
    lend_most: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    lend_keep: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # What Krater may do for a cluster: keep machines free for the next one in line, and stop smaller jobs to replace a
    # machine that a running one lost, or to start one.
    cluster_holds_machines: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default=sa.true()
    )
    cluster_stops_to_replace: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default=sa.true()
    )
    cluster_stops_to_start: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    # While a cluster waits for another machine, the ones that it still has cost nothing and use up no runtime.
    cluster_wait_is_free: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    # The share of the jobs for each server of the relay (`krater.compute.relays`). Null: all use the first.
    relay_shares: Mapped[list[int] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # The port on which its machines pass models and images on to each other (`krater.partner.model_sharing`). Null:
    # they don't.
    share_port: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # On how many machines of a site a model stays that no job uses. Null: one.
    share_copies: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # After how long without a poll admins hear of a machine (`krater.services.partner_silence`). Null: 15 minutes.
    silent_alert_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # Shells in running jobs (`krater.compute.job_shell`): on at all, and the limits of a session. Null: the
    # defaults there.
    shells: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    shell_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    shell_idle_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    shell_max_mb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True
    )
