"""when some of a model last came

Revision ID: d2f6b8a4e1c9
Revises: b7e3f1a9c5d2
Create Date: 2026-12-26 23:00:00.000000

Null, the default: nothing came yet. A release before this one never reads the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d2f6b8a4e1c9"
down_revision: str | Sequence[str] | None = "b7e3f1a9c5d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("stored_models", sa.Column("progress_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("stored_models", "progress_at")
