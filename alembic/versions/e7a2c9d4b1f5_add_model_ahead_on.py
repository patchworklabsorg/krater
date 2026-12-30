"""the partner machine that downloads a waiting job's model in advance

Revision ID: e7a2c9d4b1f5
Revises: c3e8b1f6a4d2
Create Date: 2026-12-25 01:40:00.000000

See docs/compute/models.md. A release before this one never reads the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7a2c9d4b1f5"
down_revision: str | Sequence[str] | None = "c3e8b1f6a4d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("compute_jobs", sa.Column("model_ahead_on", sa.String(length=100), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("compute_jobs", "model_ahead_on")
