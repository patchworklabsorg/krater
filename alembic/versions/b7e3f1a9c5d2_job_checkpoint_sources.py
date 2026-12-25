"""a job that starts from another job's checkpoints

Revision ID: b7e3f1a9c5d2
Revises: a4d9e1c7b3f6
Create Date: 2026-12-25 07:00:00.000000

Null, the default: the job starts with no checkpoints. A release before this one never reads the columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7e3f1a9c5d2"
down_revision: str | Sequence[str] | None = "a4d9e1c7b3f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "compute_jobs",
        sa.Column("checkpoint_sources", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
    )
    op.add_column("compute_jobs", sa.Column("checkpoint_source_bytes", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("compute_jobs", "checkpoint_source_bytes")
    op.drop_column("compute_jobs", "checkpoint_sources")
