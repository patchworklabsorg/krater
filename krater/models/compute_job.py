"""Krater Compute's jobs, the Vast instances rented for them, and their event log.

A `ComputeJob` is a container image, a command and a price rule. The scheduler (`krater.compute.scheduler`) rents a
`ComputeInstance` for it once an offer at or under its target appears; one job can have several instances over its
life (after an interruption moves it). `ComputeEvent` is the append-only log of what happened to a job.

Rates are integer micro-dollars per hour (`*_microusd`): full hourly cost, GPU plus disk, as Krater compares offers.
Budget amounts (`hold_cents`, `spend_cents`) are integer cents.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.enums import (
    ComputeEscalation,
    ComputeInstanceState,
    ComputeJobKind,
    ComputeJobState,
    ComputeOutbid,
    pg_enum,
)
from krater.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.compute_cluster import ComputeCluster
    from krater.models.compute_workspace import ComputeWorkspace
    from krater.models.definition_file import DefinitionBuild
    from krater.models.image_copy import ImageCopy
    from krater.models.image_import import ImageImport
    from krater.models.project import Project
    from krater.models.sif_upload import SifUpload
    from krater.models.stored_model import StoredModel


class ComputeJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "compute_jobs"
    __table_args__ = (
        sa.Index("ix_compute_jobs_state_queued_at", "state", "queued_at"),
        sa.CheckConstraint("target_microusd > 0 AND target_microusd <= max_microusd", name="prices"),
        # `num_gpus = 0` is a CPU-only job, which must give its cores (a NULL would pass a plain `cpu_cores >= 1`).
        sa.CheckConstraint(
            "num_gpus >= 0 AND disk_gb >= 1 AND max_runtime_minutes >= 1"
            " AND (num_gpus >= 1 OR (cpu_cores IS NOT NULL AND cpu_cores >= 1))",
            name="job_shape",
        ),
        sa.CheckConstraint("(cluster_id IS NULL) = (cluster_number IS NULL)", name="cluster_member"),
        sa.UniqueConstraint("cluster_id", "cluster_number"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, index=True
    )
    submitter_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    kind: Mapped[ComputeJobKind] = mapped_column(pg_enum(ComputeJobKind, name="compute_job_kind"), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    # The provider the job runs on (`krater.providers`), chosen at submit. Every job from before the choice is Vast's.
    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="vast", server_default="vast")

    image: Mapped[str] = mapped_column(sa.String(500), nullable=False)
    command: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # Allowed Vast GPU model names (empty = any model with at least `min_gpu_ram_gb`).
    gpu_names: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    min_gpu_ram_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # 0: a CPU-only job (no GPU; `gpu_names` empty), on a provider with `ProviderInfo.cpu_only`.
    num_gpus: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)
    # CPU cores: required for a CPU-only job, an optional minimum for a GPU job. Memory: an optional minimum, GB.
    cpu_cores: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    memory_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    disk_gb: Mapped[int] = mapped_column(sa.Integer, nullable=False)

    # Start when an offer's full hourly cost is at or under the target; never pay more than the max.
    target_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    max_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    interruptible: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=True)
    max_wait_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    on_max_wait: Mapped[ComputeEscalation] = mapped_column(
        pg_enum(ComputeEscalation, name="compute_escalation"), nullable=False
    )
    # Outbid past the "move after" time: move elsewhere, or hold the paused machine (a limit order).
    on_outbid: Mapped[ComputeOutbid] = mapped_column(
        pg_enum(ComputeOutbid, name="compute_outbid"), nullable=False, default=ComputeOutbid.MOVE
    )
    max_runtime_minutes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # The member's own estimate of the data the job moves into and out of its machine, in GB (blank: no estimate).
    # Krater warns before queuing when it could cost a large share of the budget, and counts it when choosing a host.
    data_in_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    data_out_gb: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # Files from the project's inputs (`krater.services.compute_inputs`) the runner copies onto the machine before the
    # command: names, and folders ending in "/". Their total size when queued, counted as data in.
    input_names: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    inputs_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    # The finished jobs whose stored checkpoints this one starts from, by id: the one that was named, then the ones it
    # started from itself, nearest first (`compute_inputs.start_from`). A job stores only what it wrote, so all of them
    # are needed. Null for a job that starts with none. Their total size when queued, which `inputs_bytes` has too.
    checkpoint_sources: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    checkpoint_source_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # The model whose weights the runner puts on the machine before the command (`krater.services.job_models`), as the
    # team named it. `model_split`: each machine of a cluster gets only its own layers.
    model_name: Mapped[str | None] = mapped_column(sa.String(300), nullable=True)
    model_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("stored_models.id"), nullable=True, index=True
    )
    # The most that one machine gets of it. `inputs_bytes` has it too: it is data into the machine.
    model_share_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    model_split: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # The partner machine that downloads it while the job waits (`krater.partner.models_ahead`), by its provider's id.
    model_ahead_on: Mapped[str | None] = mapped_column(sa.String(100), nullable=True)
    # A smoke test (`krater.services.smoke`): the runner stops the command after this many minutes and the job
    # succeeds. Null for an ordinary job.
    smoke_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # How often the runner uploads changed checkpoint files to storage, in minutes (`--checkpoint-upload`). Null: the
    # default (`krater.compute.runner_api.CHECKPOINT_SYNC_SECONDS`). Jobs only: a box saves /workspace on its own timer.
    checkpoint_upload_minutes: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # Stop the job (a box: stop it) once it has cost this much, in cents; None for no cap of its own. Checked
    # while it runs, against `spend_cents`.
    max_spend_cents: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # The CUDA major version the image was built for (`krater.services.image_checks`): only machines whose driver
    # supports it are rented. None when the image doesn't say.
    min_cuda_major: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    # The image's compressed size when it was queued, if its registry said: a machine that never starts names it.
    image_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # The SIF built from the image (`krater.compute.image_import`), for a job on a provider that runs SIF files: the job
    # waits until it's ready. Null: the job runs its copy, or `image` as named.
    image_import_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("image_imports.id"), nullable=True, index=True
    )
    # Patchwork's private copy of the image (`krater.compute.image_copy`), for a job on a Docker provider with image
    # imports on: the job waits until it's ready, and its machines pull it from Krater. Null: `image` as named.
    image_copy_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("image_copies.id"), nullable=True, index=True
    )
    # The build of the team's own definition file that the job runs instead of an image
    # (`krater.services.definition_files`), chosen when it was queued and kept for all its machines. `image` then only
    # describes it.
    definition_build_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("definition_builds.id"), nullable=True, index=True
    )
    # The same, for a SIF that the team uploaded (`krater.compute.sif_upload`). A job has at most one of the two.
    sif_upload_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("sif_uploads.id"), nullable=True, index=True
    )

    state: Mapped[ComputeJobState] = mapped_column(pg_enum(ComputeJobState, name="compute_job_state"), nullable=False)
    # Why the job is where it is, for the member: "waiting for an RTX 4090 bid at or under $0.20/h", ...
    state_reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    queued_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    # When it last started waiting for a machine (submitted or requeued), by the wall clock: unlike `queued_at`, never
    # moved forward for the time compute was stopped. For wait-time data (`ComputeWaitSample`).
    wait_started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Since when Krater itself keeps it from renting (`Scheduler._pulls_short`): its max wait stands still meanwhile.
    held_since: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # An admin's priority for this job alone (`krater.services.queue_priority`). Null: its project's.
    queue_priority: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    # Passes in a row in which the registry didn't say which image it names.
    image_lookup_failures: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    exit_code: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # Whether its last checkpoints, its outputs and its log were stored when it ended, and what wasn't
    # (`krater.services.saved_files`). Null: Krater claims nothing.
    saved_files: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)

    # Budget held for this job while it runs (its expected cost), so two jobs can't spend the same dollars, and
    # what it has spent so far. Both cents. The hold is released (0) when the job ends.
    hold_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    spend_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    # When the scheduler wrote the notice of its end for the project's channel (batch jobs only), or decided none
    # was due. Null until then.
    end_notified_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # A box's saved /workspace (`krater.services.workspaces`): its own, or one an earlier box saved that it continues.
    # Null for a box queued by a release before workspaces (it uses its per-job path) and for a batch job.
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_workspaces.id"), nullable=True, index=True
    )
    # When the team asked to end the box after saving /workspace ("End box"): the scheduler asks the runner to save,
    # then cancels the box and destroys its machine once the save is confirmed or the sync deadline passes.
    end_requested_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    # When the team (or an admin) marked this as a final run of the project (`krater.services.result_archive`). A label:
    # an unmarked run's results are archived too.
    final_run_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    # A cluster's job has one row for each machine (`ComputeCluster`): which cluster, and which machine from 1. Only the
    # cluster's own code starts, ends or requeues such a row (`krater.compute.clusters`).
    cluster_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_clusters.id"), nullable=True
    )
    cluster_number: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    # When Krater last stopped it to make room for a cluster: it is next in line among jobs of its priority. Null once
    # it has a machine again.
    made_room_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    project: Mapped[Project] = relationship()
    cluster: Mapped[ComputeCluster | None] = relationship(back_populates="members")
    workspace: Mapped[ComputeWorkspace | None] = relationship()
    image_import: Mapped[ImageImport | None] = relationship()
    image_copy: Mapped[ImageCopy | None] = relationship()
    definition_build: Mapped[DefinitionBuild | None] = relationship()
    sif_upload: Mapped[SifUpload | None] = relationship()
    model: Mapped[StoredModel | None] = relationship()
    instances: Mapped[list[ComputeInstance]] = relationship(back_populates="job", order_by="ComputeInstance.attempt")

    @property
    def is_active(self) -> bool:
        return self.state in ACTIVE_JOB_STATES

    @property
    def machines(self) -> int:
        """How many machines the job that this row belongs to runs on at once."""
        return self.cluster.machines if self.cluster is not None else 1

    @property
    def whole(self) -> ComputeJob | ComputeCluster:
        """What people see as the job: the cluster of a machine's row, else the row itself. Both have a name, a state,
        a reason and what it costs."""
        return self.cluster or self

    @property
    def named_inputs_bytes(self) -> int:
        """The size of `input_names` alone: `inputs_bytes` without the model and another job's checkpoints."""
        return (self.inputs_bytes or 0) - (self.model_share_bytes or 0) - (self.checkpoint_source_bytes or 0)

    @property
    def checkpoints_from(self) -> str | None:
        """The id of the job whose checkpoints it starts from."""
        return self.checkpoint_sources[0] if self.checkpoint_sources else None

    @property
    def ran_sif_sha256(self) -> str | None:
        """The sha256 of the SIF that this job's last machine got. None if Krater noted none."""
        return next((row.sif_sha256 for row in reversed(self.instances) if row.sif_sha256), None)

    @property
    def cpu_only(self) -> bool:
        """A job with no GPU (`num_gpus = 0`), which says its cores instead (docs/compute/multi-cloud.md 4.9)."""
        return self.num_gpus == 0

    @property
    def cores_text(self) -> str:
        """Says "8 cores": what events, reasons and pages say for a CPU-only job's machine instead of a GPU name."""
        return cores_text(self.cpu_cores or 0)

    @property
    def is_limit_order(self) -> bool:
        """One price (target = max) that holds its machine when outbid: what the forms and the CLI call a limit
        order."""
        return self.on_outbid is ComputeOutbid.HOLD and self.target_microusd == self.max_microusd

    def __repr__(self) -> str:
        return f"<ComputeJob{self.id} {self.state.value} {self.image!r}>"


def one_row_each() -> sa.ColumnElement[bool]:
    """Only machine 1's row of a cluster job, for lists and counts of jobs."""
    return sa.or_(ComputeJob.cluster_number.is_(None), ComputeJob.cluster_number == 1)


#: States in which a job holds budget and may have a live instance.
ACTIVE_JOB_STATES = frozenset(
    {ComputeJobState.STARTING, ComputeJobState.RUNNING, ComputeJobState.PAUSED, ComputeJobState.STOPPED}
)
FINISHED_JOB_STATES = frozenset({ComputeJobState.SUCCEEDED, ComputeJobState.FAILED, ComputeJobState.CANCELLED})


class ComputeInstance(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "compute_instances"
    __table_args__ = (
        sa.UniqueConstraint("job_id", "attempt", name="job_attempt"),
        # uq_compute_instances_provider: the provider's id for a machine is unique within that provider.
        sa.UniqueConstraint("provider", "provider_instance_id"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_jobs.id"), nullable=False, index=True
    )
    attempt: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # The Vast label, unique per instance: how a create whose response was lost is found again.
    label: Mapped[str] = mapped_column(sa.String(100), nullable=False, unique=True)
    # Which provider (`krater.providers`, the value of KRATER_COMPUTE_MODE) the machine is rented from.
    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="vast", server_default="vast")
    # The provider's own id for the machine, as a string: Vast's are integers, AWS's `i-0abc...`, HTCondor's `1234.0`.
    provider_instance_id: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    state: Mapped[ComputeInstanceState] = mapped_column(
        pg_enum(ComputeInstanceState, name="compute_instance_state"), nullable=False
    )

    # The image's digest when Krater rented this machine (`krater.registry.resolve_digest`), and whether Krater
    # launched exactly that digest (`KRATER_COMPUTE_PIN_IMAGE_DIGEST`) rather than the tag. Null if the registry
    # couldn't say. Unpinned, the machine pulls the tag a moment later, which is normally the same image.
    image_digest: Mapped[str | None] = mapped_column(sa.String(80), nullable=True)
    # The sha256 of the SIF that this machine got, if it got one. The image's row changes when Krater signs or
    # builds the SIF again. Null for a machine from before 2026-12-23 too.
    sif_sha256: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    # The machine's login for its job's `ImageCopy` (`krater.compute.pull_login`): only its sha256, and only until the
    # runner starts. `pull_expires_at` stays, and says that this machine pulls Patchwork's copy.
    pull_token_hash: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    pull_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When that copy last gave the machine a part of the image, when Krater last couldn't (its storage was down), and
    # when the runner first started, so the image had arrived (`krater.compute.image_copy.registry_fault`).
    pull_served_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    pull_failed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    pulled_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    image_pinned: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    # Krater told the runner, when it last started, to make a shell ready (`krater.compute.job_shell`). The sandbox is
    # made with one or without, so what changes later is too late for it.
    shell_offered: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default=sa.false())

    provider_offer_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    provider_machine_id: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    gpu_name: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    interruptible: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    # The GPU price per hour Krater rented at (the bid for interruptible), the disk per hour, and their sum.
    gpu_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    disk_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    # The provider's price multiplier when Krater rented it (`ComputeProviderSettings.price_multiplier_bp`): every
    # rate and accrual on this row is the provider's own price times it, so it is what the budget pays. A later change
    # to the setting moves new rentals only. `krater.compute.spend.list_microusd` turns a figure back into the
    # provider's own price.
    price_multiplier_bp: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=10_000, server_default="10000")
    # The host's prices for data into the machine (Vast's `inet_down_cost`: the image pull, datasets, checkpoint
    # restores) and out of it (`inet_up_cost`: checkpoints, outputs), in micro-dollars per GB, and what Vast had
    # charged for transfer at the last hourly reconciliation. Billed per GB on top of the hourly cost.
    transfer_in_microusd_per_gb: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    transfer_out_microusd_per_gb: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    transfer_charged_microusd: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # The host's network speeds from its offer (Vast's `inet_down`, `inet_up`, Mbps): they bound what the runner may
    # report it moved, and set how long the image pull takes.
    link_down_mbps: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    link_up_mbps: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # The image's compressed size (`krater.registry`), which the host downloads before the container starts.
    image_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # Bytes the container received and sent since its job's first start on this machine, as its runner reports them
    # (each report bounded by what the link could carry since the last), when it last reported, and how many of
    # them the live estimate has priced so far (`krater.compute.spend`).
    net_in_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    net_out_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    net_reported_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    net_priced_in_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    net_priced_out_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    # Krater's own estimate split by what it's for, in micro-dollars: kept as estimated even after reconciliation
    # replaces `accrued_microusd` with Vast's figure, so the two can be compared item by item.
    est_gpu_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    est_disk_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    est_image_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    est_transfer_in_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    est_transfer_out_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    # Vast's charges at the last reconciliation by item type (`gpu`, `disk`, `bwd`, `bwu`, ...), in micro-dollars.
    charged_items: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # For outbid-risk data: the cheapest GPU price the offer allowed when rented (its minimum bid, or `dph_base` on
    # demand), against `gpu_microusd`, what Krater paid; and how often the machine was outbid.
    market_gpu_microusd: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    outbid_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")

    last_provider_status: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When Krater started watching it again after not seeing it for a while (Krater itself was down). The runner's
    # deadlines count from here at the earliest, so a Krater outage doesn't read as a silent runner.
    watch_resumed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    running_since: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When it last went from not running to running (first start, or resume after a pause): Vast restarts the
    # container then, so the runner must start again within the start deadline.
    entered_running_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Seconds this instance has spent running in its current run (what max runtime limits), added up by the spend
    # accrual; reset when a stopped box is resumed.
    run_seconds: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    paused_since: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # What this instance has cost so far by Krater's estimate (disk from create, GPU only while running), and up to
    # when. Hourly reconciliation with Vast's charges corrects it.
    accrued_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    accrued_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Vast's own charges for it at the last hourly reconciliation (`krater.compute.reconcile`).
    charged_microusd: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    charged_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The runner on the machine: its token (sha256 only; the token itself is only in the machine's environment),
    # when it last started, how many times, and its last heartbeat.
    runner_token_hash: Mapped[str | None] = mapped_column(sa.String(64), nullable=True, unique=True)
    runner_started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    runner_starts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    # How many starts the runner must have reported to count as running now: 1 at first, one more after each pause
    # (Vast restarts the container on resume). Counted, not timed: the runner usually reports before the scheduler's
    # next pass even notices the machine is running.
    runner_starts_needed: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1, server_default="1")
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    last_heartbeat: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Boxes. Krater stops an idle box in two steps: it asks the runner to sync /workspace (`stop_requested_at`), and
    # stops the machine once the runner confirms (`last_synced_at`) or the sync deadline passes.
    stop_requested_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(sa.String(200), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # A box's runner reports every save of /workspace (`runner_api.workspace_saved`): the last one that stored
    # everything, as of when it began, and how many files and bytes the workspace held then. `last_synced_at` stays the
    # confirmation of a save Krater asked for before a stop; this is any save, timed ones too.
    workspace_saved_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    workspace_files: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    workspace_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # The last save that didn't store everything, and why (the runner's words, cut short); cleared by the next good
    # save. How many failed in a row, and when the box's team was told in Slack they keep failing.
    last_save_error: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    last_save_error_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    save_failures: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    save_failure_notified_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When Krater chose to stop this job for a cluster (`krater.compute.cluster_schedule`): it saves, then goes back in
    # the queue.
    make_room_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When the member asked to resume a stopped box (Vast restarts it only if the machine's GPU is still free).
    start_requested_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # Since when the box has looked idle (low GPU use and no open session), by its heartbeats.
    idle_since: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # A batch job's machine: when its team was warned that its GPU sat idle. Cleared once the GPU is busy again.
    idle_warned_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # How to reach a box over SSH, from Vast (the direct port when there is one).
    ssh_host: Mapped[str | None] = mapped_column(sa.String(255), nullable=True)
    ssh_port: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    # Set when Krater decides to destroy it; the scheduler retries until Vast confirms it's gone.
    destroy_requested_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    destroy_reason: Mapped[str | None] = mapped_column(sa.String(200), nullable=True)
    destroyed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    job: Mapped[ComputeJob] = relationship(back_populates="instances")

    @property
    def full_microusd(self) -> int:
        return self.gpu_microusd + self.disk_microusd

    @property
    def is_live(self) -> bool:
        """Whether this instance may exist on Vast (and bill)."""
        return self.state not in (ComputeInstanceState.DESTROYED, ComputeInstanceState.CREATE_FAILED)

    def __repr__(self) -> str:
        return f"<ComputeInstance {self.label} {self.provider}={self.provider_instance_id} {self.state.value}>"


class SpendReconciliation(UUIDPrimaryKeyMixin, Base):
    """One project's hourly check of Vast's charges against Krater's estimate."""

    __tablename__ = "spend_reconciliations"
    __table_args__ = (sa.Index("ix_spend_reconciliations_project_id_checked_at", "project_id", "checked_at"),)

    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    instance_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    estimate_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    actual_microusd: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    # Whether the difference passed the project's reconciliation alert threshold.
    alerted: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    # Per instance: {"provider_instance_id", "estimate_microusd", "actual_microusd"} (rows before 2026-10-15 say
    # "provider_instance_id", an integer).
    details: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)


class ComputeEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only: what happened to a job (rented, paused, bid raised, moved, stopped, destroyed, ...)."""

    __tablename__ = "compute_events"
    __table_args__ = (sa.Index("ix_compute_events_job_id_at", "job_id", "at"),)

    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("compute_jobs.id"), nullable=False)
    instance_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_instances.id"), nullable=True
    )
    kind: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    message: Mapped[str] = mapped_column(sa.Text, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    # The order events were recorded in, from a sequence. Pages list a job's events by this, not `at`: the events of
    # one scheduler pass share the time the pass began, which can be before the job was even queued.
    seq: Mapped[int] = mapped_column(
        sa.BigInteger, server_default=sa.text("nextval('compute_events_seq')"), nullable=False
    )

    def __repr__(self) -> str:
        return f"<ComputeEvent {self.kind} job={self.job_id}>"


def cores_text(cores: int) -> str:
    """Says "1 core" or "8 cores"."""
    return f"{cores} core" + ("" if cores == 1 else "s")
