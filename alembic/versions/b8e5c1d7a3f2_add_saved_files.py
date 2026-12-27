"""add whether a job's last files were saved

Revision ID: b8e5c1d7a3f2
Revises: a7d4b9e2c6f1
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "b8e5c1d7a3f2"
down_revision = "a7d4b9e2c6f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("compute_jobs", sa.Column("saved_files", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("compute_jobs", "saved_files")
