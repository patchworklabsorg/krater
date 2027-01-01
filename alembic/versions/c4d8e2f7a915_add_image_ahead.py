"""one machine gets a waiting job's image

Revision ID: c4d8e2f7a915
Revises: f1c6a9d3b2e8
Create Date: 2026-12-29 02:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4d8e2f7a915"
down_revision: str | Sequence[str] | None = "f1c6a9d3b2e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("compute_jobs", sa.Column("image_ahead_on", sa.String(length=100), nullable=True))
    op.add_column("partner_machines", sa.Column("gets_ahead", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("partner_machines", "gets_ahead")
    op.drop_column("compute_jobs", "image_ahead_on")
