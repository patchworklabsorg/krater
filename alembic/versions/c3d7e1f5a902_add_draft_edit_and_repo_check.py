"""add a draft's last edit and its last repository check

Revision ID: c3d7e1f5a902
Revises: 5aa19493e056
Create Date: 2026-12-22 14:00:00.000000

`project_revisions.edited_at` is when the team last saved the draft, and `project_revisions.repo_check` what Stash
last said about its repository link (`krater.services.repo_access`). Both feed the admin list of unsubmitted drafts
(`krater.services.drafts`). Null on every row from before: Krater didn't record either.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3d7e1f5a902"
down_revision: str | Sequence[str] | None = "5aa19493e056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("project_revisions", sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("project_revisions", sa.Column("repo_check", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("project_revisions", "repo_check")
    op.drop_column("project_revisions", "edited_at")
