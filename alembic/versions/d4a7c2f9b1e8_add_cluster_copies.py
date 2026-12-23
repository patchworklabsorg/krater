"""add copies of a cluster's checkpoints on its machines

Revision ID: d4a7c2f9b1e8
Revises: b3f8d1c6e9a2
Create Date: 2026-12-23 23:00:00.000000

`krater.compute.cluster_copies`: which machine has which finished step, and what the round starts from.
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


def downgrade() -> None:
    """Downgrade schema."""
    for name in ("images", "clusters"):
        op.drop_column("partner_machines", name)
    for name in ("keeps", "fetches", "copies", "stored"):
        op.drop_column("compute_cluster_links", name)
    for name in ("copy_since", "copy_step", "spares", "failed_copies", "fetch", "resumes"):
        op.drop_column("compute_clusters", name)
