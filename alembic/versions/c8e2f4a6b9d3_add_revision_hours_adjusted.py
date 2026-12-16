"""add project_revisions.hours_adjusted and full_hours_adjusted: an admin's change to the hours a team asked for

Revision ID: c8e2f4a6b9d3
Revises: d3f7a2c9e4b1
Create Date: 2026-12-16 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8e2f4a6b9d3"
down_revision: str | Sequence[str] | None = "d3f7a2c9e4b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("project_revisions", sa.Column("hours_adjusted", sa.Float(), nullable=True))
    op.add_column("project_revisions", sa.Column("full_hours_adjusted", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("project_revisions", "full_hours_adjusted")
    op.drop_column("project_revisions", "hours_adjusted")
