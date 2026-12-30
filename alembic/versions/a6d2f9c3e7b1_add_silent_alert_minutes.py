"""after how long without a poll admins hear of a partner's machine

Revision ID: a6d2f9c3e7b1
Revises: c4d8e2f7a915
Create Date: 2026-12-30 12:00:00.000000

Null, the default: 15 minutes. A release before this one never reads the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a6d2f9c3e7b1"
down_revision: str | Sequence[str] | None = "c4d8e2f7a915"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("compute_provider_settings", sa.Column("silent_alert_minutes", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("compute_provider_settings", "silent_alert_minutes")
