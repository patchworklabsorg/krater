"""ComputeMetric: one minute of a rented machine's resource use, mean and peak, as its runner measured it
(runner/metrics.go).

The runner folds a minute of samples into one record and keeps records while Krater is unreachable, so a record can
arrive long after its minute; `sampled_at` is when its minute ended, by Krater's clock (the runner sends the record's
age, not its own time). `(instance_id, boot, seq)` is unique: `boot` names one run of the runner on the machine and
`seq` counts its records, so a record sent again after a lost answer is stored once.

The runner runs the member's code as root and holds the token, so every figure is a claim: display only. Krater bills,
caps and stops nothing on these rows. `krater.compute.metrics` bounds what it stores and deletes old rows.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base
from krater.models.mixins import UUIDPrimaryKeyMixin


class ComputeMetric(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "compute_metrics"
    __table_args__ = (
        sa.UniqueConstraint("instance_id", "boot", "seq", name="uq_compute_metrics_instance_boot_seq"),
        sa.Index("ix_compute_metrics_instance_id_sampled_at", "instance_id", "sampled_at"),
        sa.Index("ix_compute_metrics_job_id_sampled_at", "job_id", "sampled_at"),
        sa.Index("ix_compute_metrics_sampled_at", "sampled_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("compute_jobs.id"), nullable=False)
    instance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_instances.id"), nullable=False
    )
    boot: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    seq: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    sampled_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    # How long the record covers, seconds (about a minute).
    seconds: Mapped[float] = mapped_column(sa.Float, nullable=False)

    # Each figure is the minute's mean and its peak: for a level the highest sample, for a rate the busiest stretch
    # between two samples (15 s apart).
    # Cores busy, and the cores the container may use; seconds its CPU quota held it back in the minute.
    cpu_cores: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    cpu_peak_cores: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    cpu_limit: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    cpu_throttled_seconds: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    # The container's memory working set (use less inactive file cache), and its limit.
    mem_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    mem_peak_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    mem_limit_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # Processes the kernel killed for memory in this container so far (a running total).
    oom_kills: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    disk_used_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    disk_peak_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    disk_total_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # The container's network totals since its job's first start on the machine (runner/netcount.go), and its
    # throughput in bytes per second.
    net_in_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    net_out_bytes: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    net_in_bps: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    net_in_peak_bps: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    net_out_bps: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    net_out_peak_bps: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    # One entry per GPU: vendor (nvidia, amd, intel), index, name, util and util_peak (%), mem_bytes, mem_peak_bytes,
    # mem_total_bytes, temp_c and temp_peak_c, power_w, power_peak_w, power_limit_w; a figure the GPU didn't give is
    # left out.
    gpus: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # The runner's own restores and saves in the minute, a part of the network figures, by area ("checkpoints",
    # "workspace" ...): {"in_bytes", "out_bytes", "in_bps", "in_peak_bps", "out_bps", "out_peak_bps"}. Areas that
    # moved nothing are left out.
    sync: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    def __repr__(self) -> str:
        return f"<ComputeMetric instance={self.instance_id} seq={self.seq} at={self.sampled_at:%Y-%m-%d %H:%M}>"
