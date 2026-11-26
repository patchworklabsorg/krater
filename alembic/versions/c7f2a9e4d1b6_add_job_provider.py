"""add each job's provider and a project's allowed providers

Revision ID: c7f2a9e4d1b6
Revises: b3e8d1f4a7c2
Create Date: 2026-11-26 23:00:00.000000

Each job names the provider it runs on (`compute_jobs.provider`); every job so far ran on Vast, so the server default
fills them in. A project's compute overrides gain the providers its jobs may use (`allowed_providers`, null: every
enabled provider).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7f2a9e4d1b6"
down_revision: str | Sequence[str] | None = "b3e8d1f4a7c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("compute_jobs", sa.Column("provider", sa.String(32), nullable=False, server_default="vast"))
    op.add_column(
        "project_compute_settings",
        sa.Column("allowed_providers", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("project_compute_settings", "allowed_providers")
    op.drop_column("compute_jobs", "provider")
