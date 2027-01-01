"""add the result_archives columns that say what Stash has: its staff-only record of the archive

Revision ID: e8b3d6f1a4c7
Revises: b5e9c2a7d4f1
Create Date: 2026-12-31 05:00:00.000000

See docs/compute/result-archive.md "The record in Stash".
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e8b3d6f1a4c7"
down_revision: str | Sequence[str] | None = "b5e9c2a7d4f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("result_archives", sa.Column("stash_record", sa.String(length=16), nullable=True))
    op.add_column("result_archives", sa.Column("stash_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("result_archives", sa.Column("stash_next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("result_archives", sa.Column("stash_last_error", sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("result_archives", "stash_last_error")
    op.drop_column("result_archives", "stash_next_attempt_at")
    op.drop_column("result_archives", "stash_attempts")
    op.drop_column("result_archives", "stash_record")
