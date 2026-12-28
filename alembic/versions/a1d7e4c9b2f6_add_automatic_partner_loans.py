"""production lends idle partner machines to staging by itself

Revision ID: a1d7e4c9b2f6
Revises: c8f3a6e1b4d7
Create Date: 2026-12-27 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1d7e4c9b2f6"
down_revision: str | Sequence[str] | None = "c8f3a6e1b4d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("partner_machines", sa.Column("busy_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("partner_machines", sa.Column("lend_ended_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("compute_provider_settings", sa.Column("lend_most", sa.Integer(), nullable=True))
    op.add_column("compute_provider_settings", sa.Column("lend_keep", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("compute_provider_settings", "lend_keep")
    op.drop_column("compute_provider_settings", "lend_most")
    op.drop_column("partner_machines", "lend_ended_at")
    op.drop_column("partner_machines", "busy_at")
