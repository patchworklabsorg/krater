"""each server's share of the jobs, for a relay with more than one

Revision ID: a4d9e1c7b3f6
Revises: e7a2c9d4b1f5
Create Date: 2026-12-25 02:30:00.000000

Null, the default: every job uses the first server. A release before this one never reads the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4d9e1c7b3f6"
down_revision: str | Sequence[str] | None = "e7a2c9d4b1f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "compute_provider_settings",
        sa.Column("relay_shares", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("compute_provider_settings", "relay_shares")
