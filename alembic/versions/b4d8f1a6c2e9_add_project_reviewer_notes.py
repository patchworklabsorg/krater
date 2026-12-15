"""add projects.reviewer_notes and projects.ospool_notes: reviewers' internal notes and their notes for OSPool

Revision ID: b4d8f1a6c2e9
Revises: a7c3e9f2b5d1
Create Date: 2026-12-15 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b4d8f1a6c2e9"
down_revision: str | Sequence[str] | None = "a7c3e9f2b5d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("reviewer_notes", sa.Text(), server_default="", nullable=False))
    op.add_column("projects", sa.Column("ospool_notes", sa.Text(), server_default="", nullable=False))


def downgrade() -> None:
    op.drop_column("projects", "ospool_notes")
    op.drop_column("projects", "reviewer_notes")
