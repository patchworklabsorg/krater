"""an admin's choice: a cluster's runtime and cost stand still while it waits for another machine

Revision ID: b7d4f2a9c1e6
Revises: e9b3d7a1c4f6
Create Date: 2026-12-24 14:30:00.000000

See docs/compute/clusters.md "The queue". A release before this one leaves the column alone, and counts that time.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7d4f2a9c1e6"
down_revision: str | Sequence[str] | None = "e9b3d7a1c4f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "compute_provider_settings",
        sa.Column("cluster_wait_is_free", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("compute_provider_settings", "cluster_wait_is_free")
