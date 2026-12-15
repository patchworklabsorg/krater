"""add compute_metrics: a minute a row of each rented machine's CPU, memory, disk, network and GPU use, mean and peak

Revision ID: d3f7a2c9e4b1
Revises: b4d8f1a6c2e9
Create Date: 2026-12-15 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d3f7a2c9e4b1"
down_revision: str | Sequence[str] | None = "b4d8f1a6c2e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "compute_metrics",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("job_id", sa.UUID(), nullable=False),
        sa.Column("instance_id", sa.UUID(), nullable=False),
        sa.Column("boot", sa.String(length=32), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("sampled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=False),
        sa.Column("cpu_cores", sa.Float(), nullable=True),
        sa.Column("cpu_peak_cores", sa.Float(), nullable=True),
        sa.Column("cpu_limit", sa.Float(), nullable=True),
        sa.Column("cpu_throttled_seconds", sa.Float(), nullable=True),
        sa.Column("mem_bytes", sa.BigInteger(), nullable=True),
        sa.Column("mem_peak_bytes", sa.BigInteger(), nullable=True),
        sa.Column("mem_limit_bytes", sa.BigInteger(), nullable=True),
        sa.Column("oom_kills", sa.BigInteger(), nullable=True),
        sa.Column("disk_used_bytes", sa.BigInteger(), nullable=True),
        sa.Column("disk_peak_bytes", sa.BigInteger(), nullable=True),
        sa.Column("disk_total_bytes", sa.BigInteger(), nullable=True),
        sa.Column("net_in_bytes", sa.BigInteger(), nullable=True),
        sa.Column("net_out_bytes", sa.BigInteger(), nullable=True),
        sa.Column("net_in_bps", sa.Float(), nullable=True),
        sa.Column("net_in_peak_bps", sa.Float(), nullable=True),
        sa.Column("net_out_bps", sa.Float(), nullable=True),
        sa.Column("net_out_peak_bps", sa.Float(), nullable=True),
        sa.Column("gpus", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("sync", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.ForeignKeyConstraint(["instance_id"], ["compute_instances.id"]),
        sa.ForeignKeyConstraint(["job_id"], ["compute_jobs.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("instance_id", "boot", "seq", name="uq_compute_metrics_instance_boot_seq"),
    )
    op.create_index("ix_compute_metrics_instance_id_sampled_at", "compute_metrics", ["instance_id", "sampled_at"])
    op.create_index("ix_compute_metrics_job_id_sampled_at", "compute_metrics", ["job_id", "sampled_at"])
    op.create_index("ix_compute_metrics_sampled_at", "compute_metrics", ["sampled_at"])


def downgrade() -> None:
    op.drop_index("ix_compute_metrics_sampled_at", table_name="compute_metrics")
    op.drop_index("ix_compute_metrics_job_id_sampled_at", table_name="compute_metrics")
    op.drop_index("ix_compute_metrics_instance_id_sampled_at", table_name="compute_metrics")
    op.drop_table("compute_metrics")
