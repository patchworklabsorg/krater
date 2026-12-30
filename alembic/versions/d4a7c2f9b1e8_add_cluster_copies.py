"""add copies of a cluster's checkpoints on its machines, and what the machines and their links are used for

Revision ID: d4a7c2f9b1e8
Revises: b3f8d1c6e9a2
Create Date: 2026-12-23 23:00:00.000000

`krater.compute.cluster_copies`: which machine has which finished step, and what the round starts from.
`krater.compute.machine_use`: a partner machine's own use, now and over time. And the speed of a cluster's links.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4a7c2f9b1e8"
down_revision: str | Sequence[str] | None = "b3f8d1c6e9a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json(name: str, default: str) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(), nullable=False, server_default=default)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("compute_clusters", _json("resumes", "[]"))
    op.add_column("compute_clusters", _json("fetch", "[]"))
    op.add_column("compute_clusters", _json("failed_copies", "[]"))
    op.add_column("compute_clusters", _json("spares", "[]"))
    op.add_column("compute_clusters", sa.Column("copy_step", sa.BigInteger(), nullable=True))
    op.add_column("compute_clusters", sa.Column("copy_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("compute_cluster_links", _json("stored", "[]"))
    op.add_column("compute_cluster_links", _json("copies", "{}"))
    for name in ("fetches", "keeps"):
        op.add_column("compute_cluster_links", sa.Column(name, sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("partner_machines", _json("clusters", "[]"))
    op.add_column("partner_machines", _json("images", "[]"))
    op.add_column("compute_cluster_links", sa.Column("speeds", postgresql.JSONB(), nullable=True))
    op.add_column("partner_machines", sa.Column("use", postgresql.JSONB(), nullable=True))
    op.add_column("partner_machines", sa.Column("use_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "partner_machine_metrics",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("machine_id", sa.UUID(), nullable=False),
        sa.Column("sampled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=True),
        sa.Column("cpu_percent", sa.Float(), nullable=True),
        sa.Column("cpu_peak_percent", sa.Float(), nullable=True),
        sa.Column("cpu_cores", sa.Integer(), nullable=True),
        sa.Column("mem_bytes", sa.BigInteger(), nullable=True),
        sa.Column("mem_total_bytes", sa.BigInteger(), nullable=True),
        sa.Column("disk_used_bytes", sa.BigInteger(), nullable=True),
        sa.Column("disk_total_bytes", sa.BigInteger(), nullable=True),
        sa.Column("net_in_bps", sa.Float(), nullable=True),
        sa.Column("net_out_bps", sa.Float(), nullable=True),
        sa.Column("net_speed_bps", sa.Float(), nullable=True),
        _json("gpus", "[]"),
        sa.ForeignKeyConstraint(
            ["machine_id"],
            ["partner_machines.id"],
            name=op.f("fk_partner_machine_metrics_machine_id_partner_machines"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_partner_machine_metrics")),
    )
    op.create_index(
        "ix_partner_machine_metrics_machine_id_sampled_at", "partner_machine_metrics", ["machine_id", "sampled_at"]
    )
    op.create_index("ix_partner_machine_metrics_sampled_at", "partner_machine_metrics", ["sampled_at"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("partner_machine_metrics")
    for name in ("use_at", "use"):
        op.drop_column("partner_machines", name)
    op.drop_column("compute_cluster_links", "speeds")
    for name in ("images", "clusters"):
        op.drop_column("partner_machines", name)
    for name in ("keeps", "fetches", "copies", "stored"):
        op.drop_column("compute_cluster_links", name)
    for name in ("copy_since", "copy_step", "spares", "failed_copies", "fetch", "resumes"):
        op.drop_column("compute_clusters", name)
